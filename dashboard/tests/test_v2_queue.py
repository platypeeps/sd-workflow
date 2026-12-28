"""The lane document and Today's Queue view (sd:2585; the Queue page until pack sd:7234).

What this slice promises: `/api/queue` draws each managed repository's lane from `sd-ship lane list`, one row per
item in one of six states (merging, next, building, blocked, cancelled, landed), with load5 and the gate slots in the header.
The only write is `/api/queue/move`: it runs `sd-ship lane move|hold|release|cancel|retry` with exactly the page's item and
place, under the session cookie, CSRF and Origin checks, and refuses a revision the queue has moved past. Retry and Approve
(`retry --manual`) show on blocked rows only when `sd-ship lane retry --help` names `--expected-head` (sd:3012); Approve
only on a manual repo. Both carry the head the row showed. Release on a running row runs `lane cancel` with the claim the
row showed as `--expected-claim` (sd:3337), and a claim that moved on since is a 409.
Re-queue on a cancelled row runs `lane retry --expected-head` with the head the row showed (sd:3398), shows only when
`lane retry --help` names a cancelled entry (pack sd:3389), and runs nothing for an item whose newest entry is not cancelled.

`sd-ship` and `sd` are stubs on PATH that answer from a fixture and log their arguments; no test reaches a real lane.
One test runs the pinned pack's own `sd-ship` on a queue under a temporary `SD_LANE_ROOT`, so the order the page asks
for is the order `lane list` then reports. `today.js` runs under JavaScriptCore (osascript) with the Today stand-in
`test_v2_today_reader` defines; `/queue` is a 404 since sd:11307.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from html import unescape
from pathlib import Path
from unittest import mock

from sd_dashboard import now_screen, pack_bin, places, queue_screen, v2
from sd_db import ship, upsert_repo
from sd_db.testing.family import patch_family
from sd_db.writes import create_item, set_setting
from support import NOW, ScreenCase
from test_v2_registry import GROUP_BLOCK
from test_v2_today import OSASCRIPT
from test_v2_today_reader import BAR, TODAY_JS, ReaderCase
from test_workflow_actions import BrowserSession

V2 = Path(v2.__file__).resolve().parent
CLOCK = queue_screen._when(NOW)
#: Today's real lane read: `ScreenCase` stands a fixture in for it in each case.
REAL_LANES = now_screen._lanes

STUB = """#!/bin/sh
# A stand-in for sd-ship and sd: log the arguments, answer from the fixture.
printf '%s\\n' "$*" >> "$QUEUE_LOG"
case "$*" in
  *"lane list") if [ -f "$QUEUE_FIXTURE.$(basename "$2")" ]; then cat "$QUEUE_FIXTURE.$(basename "$2")"; else cat "$QUEUE_FIXTURE"; fi ;;
  "lane retry --help") if [ -n "$QUEUE_NO_RETRY" ]; then echo "invalid choice: 'retry'" >&2; exit 2; fi
     if [ -n "$QUEUE_OLD_RETRY" ]; then echo "usage: sd-ship lane retry [--manual] item"; else echo "usage: sd-ship lane retry [--manual] [--expected-head EXPECTED_HEAD] item"; fi
     if [ -z "$QUEUE_OLD_REQUEUE$QUEUE_OLD_RETRY" ]; then echo "  --expected-head  ...; a cancelled entry needs it (sd:3389)"; fi ;;
  *" adjudicate "*) case "$*" in
       *--dispositions-file*) if [ -n "$QUEUE_REFUSE" ]; then printf '{"ok": false, "error": "%s"}\\n' "$QUEUE_REFUSE"; exit 3; fi
         eval "f=\\${$#}"; cp "$f" "$QUEUE_LOG.dispositions"; printf '{"ok": true, "phase": "disposition_recorded"}\\n' ;;
       *) if [ -n "$QUEUE_TEMPLATE_REFUSE" ]; then printf '{"ok": false, "error": "%s", "workflow": {"blocker": {"code": "%s", "retryable": %s}}}\\n' "$QUEUE_TEMPLATE_REFUSE" "${QUEUE_TEMPLATE_CODE:-prerequisite_failed}" "${QUEUE_TEMPLATE_RETRYABLE:-false}"; exit 3; fi
         if [ -n "$QUEUE_TEMPLATE_CRASH" ]; then echo "Traceback: $QUEUE_TEMPLATE_CRASH" >&2; exit 1; fi
         raw="$QUEUE_RAW"; [ -n "$raw" ] || raw='{"severity": "high", "path": "a.py", "line": 1, "summary": "wrong"}'
         fs=""; for d in ${QUEUE_DIGEST:-f1}; do fs="$fs${fs:+, }{\\"index\\": 1, \\"finding_digest\\": \\"$d\\", \\"raw_finding\\": $(printf '%s' "$raw" | sed "s/@D/$d/g"), \\"response_disposition\\": \\"$(case " $QUEUE_CARRIED " in (*" $d "*) echo "${QUEUE_CARRIED_AS:-rebutted}" ;; (*) echo "rebutted|parked" ;; esac)\\", \\"reason\\": \\"$(case " $QUEUE_CARRIED " in (*" $d "*) echo "Carried from the review of abc: an older reason" ;; esac)\\"}"; done
         printf '{"ok": true, "phase": "disposition_template", "proposal": {"schema_version": 1, "bindings": {"head": "h"}, "findings": [%s]}%s}\\n' "$fs" "${QUEUE_OLD_TEMPLATE-, \\"recorded_revision\\": ${QUEUE_RECORDED:-null}}" ;;
     esac ;;
  "gate status --json") printf '{"slots": 4, "holders": [{"slot": 1}], "waiters": [], "load": [1, 2, 3]}\\n' ;;
  *) if [ -n "$QUEUE_SLEEP" ]; then exec sleep "$QUEUE_SLEEP"; fi
     if [ -n "$QUEUE_CRASH" ]; then echo "Traceback: $QUEUE_CRASH" >&2; exit 1; fi
     if [ -n "$QUEUE_RETRY_REFUSE" ]; then printf '{"ok": false, "error": "%s", "code": "%s"}\\n' "$QUEUE_RETRY_REFUSE" "$QUEUE_CODE"; exit 3; fi
     if [ -n "$QUEUE_REFUSE" ]; then printf '{"ok": false, "error": "%s", "code": "%s"}\\n' "$QUEUE_REFUSE" "$QUEUE_CODE"; exit "${QUEUE_EXIT:-3}"; fi
     printf '{"ok": true}\\n' ;;
esac
"""


#: sd:9966: the blocking finding a review-blocked prepare's answer names, whole, beside its digest.
FOUND = [{"severity": "high", "path": "a.py", "line": 1, "summary": "wrong", "text": "wrong"}]
#: Six blocking findings as the prepare log binds them and as adjudicate's template carries each (`@D`: its digest).
SIX_DIGESTS = [str(n) for n in range(1, 7)]
SIX_LIVE = {"QUEUE_DIGEST": " ".join(SIX_DIGESTS),
            "QUEUE_RAW": '{"severity": "high", "path": "b@D.py", "line": @D, "summary": "finding @D whole"}'}


def specificity(selector: str) -> tuple[int, int, int]:
    """A selector's (ids, classes, elements), as the cascade ranks it: `:not`, `:is` and `:has` count their argument."""
    rest = re.sub(r"\[[^\]]*\]", "[]", selector)
    rest = re.sub(r":where\((?:[^()]|\([^()]*\))*\)", "", rest)
    rest = re.sub(r":(?:not|is|has)\(", " ", rest).replace(")", " ")
    return (len(re.findall(r"#[\w-]+", rest)),
            len(re.findall(r"\.[\w-]+|\[\]|(?<!:):[\w-]+", rest)),
            len(re.findall(r"(?:^|[\s>+~])[a-zA-Z][\w-]*|::[\w-]+", rest)))


DISPLAY = re.compile(r"(?<![\w-])display:\s*([^;}]+)")


def page_rules() -> list[tuple[int, str, str]]:
    """Each plain rule of the stylesheets today.html links, in load order: its place, one selector, its body.

    Comments are removed first: a rule commented out is no rule. `@media` and `@supports` blocks count as applying."""
    html = (v2.HERE / "today.html").read_text(encoding="utf-8")
    out = []
    for name in re.findall(r'href="/ui/([\w-]+\.css)"', html):
        sheet = v2.HERE / "static" / name
        if not sheet.is_file():
            continue
        css = re.sub(r"/\*.*?\*/", "", sheet.read_text(encoding="utf-8"), flags=re.S)
        for selectors, body in re.findall(r"([^{}@;]+)\{([^{}]*)\}", css):
            out += [(len(out), sel.strip(), body) for sel in selectors.split(",")]
    return out


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, check=True).stdout.strip()


def numbered(entries):
    """`entries` as a pack with `enqueue_seq` lists them before any move: each one's number is its place (sd:3419)."""
    return [{**row, "enqueue_seq": seq} for seq, row in enumerate(entries, 1)]


class Lane:
    """A registered git checkout, its lane folder and a stubbed `sd-ship` on PATH that lists `entries`."""

    def setUp(self):
        super().setUp()
        work = Path(self.tmp.name)
        self.checkout = work / "system"
        self.checkout.mkdir()
        git(self.checkout, "init", "-q", "-b", "main")
        git(self.checkout, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "--allow-empty",
            "-m", "Dashboard: a page (#161)")
        self.merged = git(self.checkout, "rev-parse", "HEAD")
        upsert_repo(self.connection, str(self.checkout), remote="git@example.invalid:x.git", managed=1)
        self.lane = work / "lanes" / "system" / "lane"
        (self.lane / "logs").mkdir(parents=True)
        bin_dir = work / "bin"
        bin_dir.mkdir()
        for name in ("sd-ship", "sd"):
            (bin_dir / name).write_text(STUB)
            (bin_dir / name).chmod(0o755)
        self.log, self.fixture = work / "calls.log", work / "list.json"
        self.log.write_text("")
        patch = mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}", "QUEUE_LOG": str(self.log),
                                             "QUEUE_FIXTURE": str(self.fixture), "TZ": "UTC"})
        patch.start()
        self.addCleanup(time.tzset)
        self.addCleanup(patch.stop)
        time.tzset()
        self.list(self.entries())
        prepared = self.lane / "logs" / "prepare-3-20260906T115500.log"
        prepared.write_text("prepare output")
        os.utime(prepared, (CLOCK - 300, CLOCK - 300))
        for name, text, age in (("gate-queue-notes-1.log", "", 120), ("gate-sd1775-2.log", json.dumps(
                {"status": "success", "summary": "sd-check pass (check pass)", "head": "d" * 40}), 600),
                ("gate-stale.log", "", 7 * 3600)):
            (self.lane / name).write_text(text)
            os.utime(self.lane / name, (CLOCK - age, CLOCK - age))

    def list(self, entries):
        self.fixture.write_text(json.dumps({"ok": True, "queue": str(self.lane / "queue" / "queue.json"), "entries": entries}))

    def entries(self):
        """One entry per state, plus history the page must leave out."""
        return [
            {"item": 9, "title": "Old failure, since retried", "status": "failed", "step": "prepare", "reason": "gate failed",
             "finished_at": "2026-09-06T08:00:00Z"},
            {"item": 7, "title": "Land the hub docs", "status": "merged", "merge_commit": self.merged,
             "finished_at": "2026-09-06T10:00:00Z"},
            {"item": 6, "title": "Landed yesterday", "status": "merged", "merge_commit": self.merged,
             "finished_at": "2026-09-05T10:00:00Z"},
            {"item": 5, "title": "Prepared only", "status": "prepared", "reason": "queued without --manual; merge by hand",
             "expected_head": "5" * 40, "finished_at": "2026-09-06T09:00:00Z"},
            {"item": 4, "title": "Moved head", "status": "skipped", "reason": "the worktree's HEAD moved from the queued head",
             "expected_head": "4" * 40, "finished_at": "2026-09-06T09:30:00Z"},
            {"item": 3, "title": "Merge the slice", "status": "running", "expected_head": "a" * 40, "id": "e-3",
             "started_at": "2026-09-06T11:50:00Z", "step": "merge", "lease_until": "2026-09-06T13:20:00Z",
             "holder": {"host": "hub-1", "pid": 4242, "token": "claim-token-3"}, "enqueued_on": "hub-1",
             "log_host": "hub-1"},
            {"item": 9, "title": "Old failure, since retried", "status": "pending", "expected_head": "b" * 40,
             "speculation": {"status": "success", "summary": "sd-check pass", "review": {"status": "blocking"}}},
            {"item": 12, "title": "Queue page", "status": "pending", "expected_head": "c" * 40, "held": True},
            {"item": 1, "title": "Cancelled", "status": "cancelled", "expected_head": "1" * 40, "branch": "b1",
             "finished_at": "2026-09-06T07:00:00Z"},
        ]

    def calls(self):
        return [line.split() for line in self.log.read_text().splitlines()]

    def failed(self, answer=None, **extra):
        """pack sd:8584: item 14 failed prepare at the checkout's head, enqueued here, its log in the lane's logs;
        `answer` is the log's stdout in place of prepare's JSON answer."""
        log = self.lane / "logs" / "prepare-14-20260906T100000.log"
        prepared = json.dumps({"ok": False, "error": "local review blocking: 1/1 completed", "reviewed_head": self.merged, "finding_digests": ["f1"], "findings": FOUND, "workflow": {
            "blocker": {"code": "review_blocking", "retryable": False},
            "next_action": "Run `sd-ship adjudicate --item 14` to print each blocking finding in full; fix them."}},
            indent=2)
        log.write_text(f"$ sd-ship -C /w prepare --item 14 --json\n{prepared if answer is None else answer}\n--- stderr ---\n"
                       "{\"not\": \"the answer\"}\n")
        entry = {"item": 14, "title": "Review blocked", "status": "failed", "step": "prepare",
                 "reason": "local review blocking: 1/1 completed\nhigh a.py:1 wrong", "finished_at": "2026-09-06T10:00:00Z",
                 "expected_head": self.merged, "branch": "main", "worktree": str(self.checkout),
                 "enqueued_on": ship.this_host(), "prepare_log": str(log), **extra}
        self.list(self.entries() + [entry])
        # Each case's stub may answer adjudicate otherwise for the same entry; the page keeps the last (sd:10814).
        queue_screen.forget()
        return next(row for row in queue_screen.document(self.connection, now=NOW)["lanes"][0]["rows"] if row.get("item") == 14)

    def shot_entries(self):
        """sd:6728: item 5 carries two PNGs the lane drew and one outside its logs; item 4 the warning of none."""
        drawn = self.lane / "logs" / "shots-5-20260906T090000"
        drawn.mkdir()
        (drawn / "home-dark-1440.png").write_bytes(b"\x89PNG\r\n\x1a\nshot")
        files = [str(drawn / "home-dark-1440.png"), str(drawn / "home-light-375.png"), "/elsewhere/x-dark-1440.png"]
        self.list([{**e, "shots": files} if e["item"] == 5 else {**e, "shots_warning": "shots: no Chrome found"}
                   if e["item"] == 4 else e for e in self.entries()])


class TheRows(Lane, ScreenCase):
    """`queue_screen.document` from the fixture `lane list`, the gate log and `sd gate status`."""

    def doc(self):
        return queue_screen.document(self.connection, now=NOW)

    def test_a_tripped_entry_is_a_held_tripped_row_naming_its_hold(self):
        """Lane review of pack sd:13602: the breaker's trip has its own status, so the page must still show it
        where the operator can release it: a held row naming the hold, with no move to make. sd:14254: in its
        own state, not `next`, which Now read as "next, position None" and Today counted as landing."""
        reason = "held by the lane circuit breaker at round 6 (from round 6): split the item"
        self.list(self.entries() + [{"item": 21, "title": "Tripped", "status": "tripped", "expected_head": "d" * 40,
                                     "breaker": {"round": 6, "held": reason}}])
        row = next(row for row in self.doc()["lanes"][0]["rows"] if row.get("item") == 21)
        self.assertEqual((row["state"], row["position"], row["held"], row["tripped"]), ("tripped", None, True, reason))

    def test_a_tripped_entry_is_counted_apart_and_needs_you(self):
        """sd:14254: Today's lamps count a tripped entry apart from next, and Needs you lists it to release."""
        self.list(self.entries() + [self.TRIP])
        doc = self.doc()
        nexts = sum(row["state"] == "next" for row in doc["lanes"][0]["rows"])
        summary = now_screen.lane_summary(doc)
        self.assertEqual((summary["next"], summary["tripped"]), (nexts, 1))
        (need,) = [row for row in now_screen.lane_rows(doc["lanes"]) if row["item"] == 21]
        self.assertEqual((need["kind"], need["tripped"], need["expected_head"]),
                         ("lane", "held by the lane circuit breaker at round 6", "a" * 40))
        self.assertIn("tripped", need["what"])

    TRIP = {"item": 21, "title": "Tripped", "status": "tripped", "id": "e6", "expected_head": "a" * 40,
            "breaker": {"round": 6, "held": "held by the lane circuit breaker at round 6"}}

    def test_a_tripped_entry_takes_no_place_in_the_pending_order(self):
        """Lead review advisory of pack sd:13602: a tripped row counted in the positions, so each pending row
        after it showed a place one too far. It has none; the pending rows keep 1 and 2."""
        self.list([self.TRIP] + self.entries())
        rows = [row for row in self.doc()["lanes"][0]["rows"] if row["state"] in ("next", "tripped")]
        self.assertEqual([(row["item"], row["position"]) for row in rows], [(21, None), (9, 1), (12, 2)])

    def test_the_revision_names_each_tripped_entry_by_id_and_head(self):
        """Lead review of pack sd:13602: a page read on trip six matched the lane after trip seven replaced it,
        so its Release released the new head. The revision names each tripped entry's id and head; with none
        it is the digest an older page holds."""
        sixth, seventh = self.TRIP, {**self.TRIP, "id": "e7", "expected_head": "b" * 40}
        entries = self.entries()
        self.assertNotEqual(queue_screen.lane_revision(entries + [sixth]),
                            queue_screen.lane_revision(entries + [seventh]))
        self.assertNotEqual(queue_screen.revision(entries + [sixth]), queue_screen.revision(entries + [seventh]))
        pending = [[row.get("item"), bool(row.get("held"))] for row in entries if row.get("status") == "pending"]
        self.assertEqual(queue_screen.lane_revision(entries),
                         hashlib.sha256(json.dumps(pending).encode()).hexdigest()[:16])

    def test_one_page_load_builds_the_queue_document_once(self):
        """pack sd:10077: Today's /api/now and its Queue view's /api/queue each built the ~1 s document."""
        from sd_dashboard.v2.pages import Read, today

        with mock.patch.object(queue_screen, "document", wraps=queue_screen.document) as built:
            queue = today._read(Read(connection=self.connection, now=NOW))
            lamps = REAL_LANES(self.connection, NOW)
        self.assertEqual(built.call_count, 1)
        self.assertEqual(queue, lamps)
        queue["lanes"].clear()
        self.assertTrue(queue_screen.shared(self.connection, now=NOW)["lanes"], "each reader gets its own copy")

    def test_reads_that_come_at_once_wait_for_the_one_build(self):
        import threading

        def slow(connection, *, now="", machine=None):
            time.sleep(0.2)
            return {"lanes": []}

        found = []

        def read():
            # Each request has its own connection to the one database file, as the server opens them.
            connection = sqlite3.connect(self.path)
            try:
                found.append(queue_screen.shared(connection, now=NOW))
            finally:
                connection.close()

        with mock.patch.object(queue_screen, "document", side_effect=slow) as built:
            readers = [threading.Thread(target=read) for _ in range(2)]
            for reader in readers:
                reader.start()
            for reader in readers:
                reader.join()
        self.assertEqual((built.call_count, found), (1, [{"lanes": []}] * 2))

    def test_the_shared_document_is_built_again_once_it_is_old_or_dropped(self):
        with mock.patch.object(queue_screen, "document", return_value={"lanes": []}) as built:
            queue_screen.shared(self.connection, now=NOW)
            queue_screen.forget()
            queue_screen.shared(self.connection, now=NOW)
            with mock.patch.object(queue_screen.time, "monotonic", return_value=time.monotonic() + 60):
                queue_screen.shared(self.connection, now=NOW)
        self.assertEqual(built.call_count, 3)

    def test_a_build_that_raises_keeps_nothing(self):
        with mock.patch.object(queue_screen, "document", side_effect=[OSError("gone"), {"lanes": []}]) as built:
            with self.assertRaises(OSError):
                queue_screen.shared(self.connection, now=NOW)
            self.assertEqual(queue_screen.shared(self.connection, now=NOW), {"lanes": []})
        self.assertEqual(built.call_count, 2)

    def test_the_retry_probe_runs_once_and_a_failed_probe_is_asked_again(self):
        """pack sd:10077: each read ran `sd-ship lane retry --help`, a subprocess of ~0.1 s."""
        with mock.patch.dict(os.environ, {"QUEUE_NO_RETRY": "1"}):
            self.assertIs(queue_screen.retry_help()["retry"], False)
        self.assertIs(queue_screen.retry_help()["retry"], True)
        self.assertIs(queue_screen.retry_help()["retry"], True)
        # sd:10997: a read answer serves the process life; the installed pack moves only with a restart.
        with mock.patch.object(queue_screen.time, "monotonic", return_value=time.monotonic() + 86400):
            self.assertIs(queue_screen.retry_help()["retry"], True)
        self.assertEqual(self.calls().count(["lane", "retry", "--help"]), 2)

    def test_each_lane_carries_its_checkouts_realm(self):
        """pack sd:6016: the realm tab a lane shows under is places.realm_of over its checkout. sd:15863: a row never
        set names no realm, so the lane is Personal's, as its items are on Tasks; only rules that did not read give None."""
        for text, realm in ((f"realm|work|Work|{self.checkout.parent}/*\n", "work"), ("realm|work|Work|/elsewhere/*\n", "personal"),
                            (None, "personal")):
            set_setting(self.connection, "dashboard.realms", text)
            with self.subTest(realm=realm):
                self.assertEqual([lane["realm"] for lane in queue_screen.document(self.connection, now=NOW)["lanes"]], [realm])
        unread = {"state": "error", "source": "dashboard.realms", "problems": ["locked"], "list": []}
        with mock.patch("sd_dashboard.places.realms", return_value=unread):
            self.assertEqual([lane["realm"] for lane in queue_screen.document(self.connection, now=NOW)["lanes"]], [None])

    def test_the_hoa_checkouts_lane_is_realm_hoa_before_a_glob_that_claims_it(self):
        """pack sd:7687: the hoa checkout's lane is HOA's, as its items are on Tasks, with or without a realm list."""
        hoa = mock.patch.object(places, "checkout", return_value=(str(self.checkout), self.checkout, []))
        for text in (f"realm|work|Work|{self.checkout.parent}/*\n", None):
            set_setting(self.connection, "dashboard.realms", text)
            with self.subTest(text=text), hoa:
                self.assertEqual([lane["realm"] for lane in queue_screen.document(self.connection, now=NOW)["lanes"]], ["hoa"])

    def test_a_row_links_each_screenshot_the_lane_drew_and_says_why_it_drew_none(self):
        self.shot_entries()
        rows = {row.get("item"): row for row in self.doc()["lanes"][0]["rows"]}
        self.assertEqual(rows[5]["shots"], [
            {"name": "home-dark-1440", "url": "/lane-shots/system/lane/logs/shots-5-20260906T090000/home-dark-1440.png"},
            {"name": "home-light-375", "url": "/lane-shots/system/lane/logs/shots-5-20260906T090000/home-light-375.png"}])
        self.assertEqual((rows[4]["shots_warning"], "shots" in rows[4], "shots" in rows[7]),
                         ("shots: no Chrome found", False, False))

    def test_a_current_lane_row_carries_its_branchs_pull_request(self):
        """sd:13216: a merging, next or blocked row names the pull request its branch's ship receipt holds, as a
        build run's row does; an entry with no branch, or no receipt, names none."""
        upsert_repo(self.connection, str(self.checkout), remote="https://github.com/example/system.git", managed=1)
        url = "https://github.com/example/system/pull/60"
        ship.save(self.connection, ship.receipt_key("example/system", "build/sd-12", 12), 0, {
            "repository": "example/system", "branch": "build/sd-12", "item": 12,
            "pull_request": {"number": 60, "repository": "example/system", "base": "main", "url": url}})
        self.list([{**e, "branch": "build/sd-12"} if e["item"] == 12 else e for e in self.entries()])
        # A GitHub remote reads the store's lane in process; this lane is the fixture's.
        with mock.patch.object(queue_screen, "in_process", return_value=None):
            rows = self.doc()["lanes"][0]["rows"]
        pulls = {(r["state"], r.get("item")): r["pull"] for r in rows if "pull" in r}
        self.assertEqual(pulls, {("merging", 3): "", ("next", 9): "", ("next", 12): url,
                                 ("blocked", 5): "", ("blocked", 4): ""})

    def test_each_of_the_six_states_has_its_row(self):
        rows = self.doc()["lanes"][0]["rows"]
        self.assertEqual([(row["state"], row.get("item") or row.get("builder")) for row in rows], [
            ("merging", 3), ("next", 9), ("next", 12), ("building", "queue-notes-1"), ("building", "sd1775-2"),
            ("blocked", 5), ("blocked", 4), ("cancelled", 1), ("landed", 7)])

    def worktrees(self):
        """The fixture with the worktree `lane enqueue` records on the next and blocked rows (sd:5064)."""
        self.list([{**e, "worktree": f"/work/sd-{e['item']}"} if e["status"] in ("pending", "prepared") else e
                   for e in self.entries()])

    def test_a_lane_row_carries_the_worktree_its_entry_recorded(self):
        self.worktrees()
        rows = self.doc()["lanes"][0]["rows"]
        self.assertEqual([(row["state"], row.get("worktree")) for row in rows], [
            ("merging", None), ("next", "/work/sd-9"), ("next", "/work/sd-12"), ("building", None), ("building", None),
            ("blocked", "/work/sd-5"), ("blocked", None), ("cancelled", None), ("landed", None)])

    def test_the_lane_document_names_no_attention(self):
        # sd:5921, operator answer 2: a blocked entry is a broken row of Today's Needs you, not a count of its own.
        self.assertNotIn("attention", self.doc())

    def test_merging_names_its_step_host_claim_age_and_lease(self):
        merging = self.doc()["lanes"][0]["rows"][0]
        self.assertEqual((merging["step"], merging["host"], merging["claim_age"], merging["lease_until"], merging["head"]),
                         ("merge", "hub-1", 600, "2026-09-06T13:20:00Z", "a" * 12))

    def test_the_step_comes_from_the_entry_not_a_prepare_log(self):
        # sd:3284: the entry's `step` replaces the probe for a prepare log newer than the claim. The fixture's
        # prepare log for sd:3 is newer than its claim, which the probe read as `merge`.
        entries = self.entries()
        entries[5] = {**entries[5], "step": "prepare"}
        self.list(entries)
        self.assertEqual(self.doc()["lanes"][0]["rows"][0]["step"], "prepare")

    def test_a_holder_on_another_host_is_named(self):
        # Pack sd:3283 runs an entry on any host; the hub's page shows the satellite that holds it.
        entries = self.entries()
        entries[5] = {**entries[5], "holder": {"host": "build-2", "pid": 77, "token": "t"}, "log_host": "build-2",
                      "step": "prepare"}
        self.list(entries)
        merging = self.doc()["lanes"][0]["rows"][0]
        self.assertEqual((merging["host"], merging["step"]), ("build-2", "prepare"))

    def test_a_running_entry_without_holder_or_step_reads_unknown_not_guessed(self):
        # An entry an earlier pack wrote: no holder, no step, no lease. The page shows each as not recorded.
        entries = self.entries()
        entries[5] = {key: value for key, value in entries[5].items() if key not in ("holder", "step", "lease_until", "log_host")}
        self.list(entries)
        merging = self.doc()["lanes"][0]["rows"][0]
        self.assertEqual((merging["host"], merging["step"], merging["lease_until"], merging["claim_age"]), (None, None, None, 600))

    def test_the_claim_token_reaches_the_page_only_as_the_running_rows_claim(self):
        # sd:3337: Release sends back the claim the row showed, `<holder token>:<step>`, for `--expected-claim`.
        doc = self.doc()
        self.assertEqual(doc["lanes"][0]["rows"][0]["claim"], "claim-token-3:merge")
        self.assertEqual(json.dumps(doc).count("claim-token-3"), 1)

    def test_a_running_entry_without_a_token_or_step_has_no_claim(self):
        # An entry an earlier pack wrote names no claim, so there is nothing a Release could bind to.
        for drop in ("holder", "step"):
            entries = self.entries()
            entries[5] = {key: value for key, value in entries[5].items() if key != drop}
            self.list(entries)
            self.assertIsNone(self.doc()["lanes"][0]["rows"][0]["claim"], drop)

    def test_every_managed_repository_has_a_lane_even_without_a_lane_folder(self):
        # sd:3284: the queue lives in the hub database, so a lane hosted elsewhere has no folder on this machine.
        other = Path(self.tmp.name) / "satellite-only"
        other.mkdir()
        upsert_repo(self.connection, str(other), remote="git@example.invalid:y.git", managed=1)
        self.connection.execute("UPDATE repo SET lane_host = 'build-2' WHERE path = ?", (str(other),))
        unmanaged = Path(self.tmp.name) / "not-managed"
        unmanaged.mkdir()
        upsert_repo(self.connection, str(unmanaged), remote="git@example.invalid:z.git", managed=0)
        self.connection.commit()
        Path(f"{self.fixture}.satellite-only").write_text(json.dumps({"ok": True, "queue": str(
            Path(self.tmp.name) / "lanes" / "satellite-only" / "lane" / "queue" / "queue.json"), "entries": [
            {"item": 21, "title": "Run elsewhere", "status": "pending", "expected_head": "2" * 40}]}))
        doc = self.doc()
        self.assertEqual([(lane["repo"], lane["host"]) for lane in doc["lanes"]], [("satellite-only", "build-2"), ("system", "hub")])
        self.assertEqual([row["item"] for row in doc["lanes"][0]["rows"]], [21])
        self.assertEqual(doc["managed"], 2)
        self.assertNotIn(["-C", str(unmanaged), "lane", "list"], self.calls())

    def test_a_managed_repository_with_no_checkout_here_is_named_not_dropped(self):
        gone = Path(self.tmp.name) / "gone"
        upsert_repo(self.connection, str(gone), remote="git@example.invalid:g.git", managed=1)
        self.connection.commit()
        doc = self.doc()
        self.assertEqual(([lane["repo"] for lane in doc["lanes"]], [p["repo"] for p in doc["problems"]]),
                         (["system"], [str(gone)]))

    def test_next_rows_carry_order_gate_head_and_hold(self):
        first, second = self.doc()["lanes"][0]["rows"][1:3]
        self.assertEqual((first["position"], first["gate"], first["gate_summary"], first["head"], first["held"]),
                         (1, "success", "sd-check pass", "b" * 12, False))
        self.assertEqual((second["position"], second["gate"], second["held"]), (2, "not gated", True))
        # sd:13935: the lane's early review verdict, a turn before prepare; none before one ran.
        self.assertEqual((first["review"], second["review"]), ("blocking", None))

    def early(self, review):
        """The `review` and `review_summary` of a pending row whose speculation recorded `review` (sd:13979)."""
        self.list([{"item": 9, "title": "Waiting", "status": "pending", "expected_head": "b" * 40,
                    "speculation": {"status": "success", "summary": "sd-check pass", "review": review}}])
        [row] = [row for row in self.doc()["lanes"][0]["rows"] if row["state"] == "next"]
        return row["review"], row["review_summary"]

    def test_a_next_row_says_what_its_early_review_found_or_why_it_gave_no_verdict(self):
        """sd:13979. The row carried the verdict's one word; the blocker count and the reason of a review
        that gave no verdict stayed in the queue file."""
        self.assertEqual(self.early({"status": "blocking", "blockers": 2, "head": "b" * 40}), ("blocking", "2 blockers"))
        self.assertEqual(self.early({"status": "blocking", "blockers": 1}), ("blocking", "1 blocker"))
        self.assertEqual(self.early({"status": "clean", "blockers": 0, "head": "b" * 40}), ("clean", None))
        self.assertEqual(self.early({"status": "skipped", "reason": "the review fell short of its policy"}),
                         ("skipped", "the review fell short of its policy"))

    def test_an_early_review_of_another_shape_is_shown_as_read_never_guessed(self):
        """What the queue file holds is checked before it is shown: a count that is no whole number is no
        count, a reason is one bounded line, and a review that is no object is no verdict."""
        for count in (True, -1, "2", 1.5, None, [2], float("inf"), 10 ** 30):
            with self.subTest(count=count):
                self.assertEqual(self.early({"status": "blocking", "blockers": count})[1],
                                 f"{10 ** 30} blockers" if count == 10 ** 30 else None)
        self.assertEqual(self.early({"status": "error", "reason": "  first line\nsecond <b>line</b>\n"}),
                         ("error", "first line"))
        self.assertEqual(self.early({"status": "error", "reason": "é" * 900}), ("error", "é" * 300))
        self.assertEqual(self.early({"status": "error", "reason": {"not": "text"}}), ("error", None))
        self.assertEqual(self.early({"status": ["blocking"]}), (None, None))
        shapes: tuple[object, ...] = (None, "blocking", ["blocking"], 3, {})
        for review in shapes:
            with self.subTest(review=review):
                self.assertEqual(self.early(review), (None, None))

    def test_a_live_or_blocked_row_carries_its_items_hotfix_mark_and_revision(self):
        """The Hotfix control on a lane row marks the entry's item, a bundle's lead: the row carries its mark, the
        revision the edit route checks and the bundle's items, lead first; an ended row carries none."""
        from sd_db import workflow
        while (self.connection.execute("SELECT max(id) FROM item").fetchone()[0] or 0) < 12:
            create_item(self.connection, kind="task", title="Filler", status="planning", priority=3)
        # A mark is for the pack and system only (sd:12792).
        upsert_repo(self.connection, "~/repos/example/sd-workflow", managed=1)
        self.connection.execute("UPDATE item SET repo = '~/repos/example/sd-workflow'")
        workflow.edit_item(self.connection, 12, {"hotfix": "hot"}, who="test")
        self.list([{**e, "closes": [9, "x"]} if e["item"] == 12 else e for e in self.entries()])
        rows = {(row.get("item"), row["state"]): row for row in self.doc()["lanes"][0]["rows"]}
        held = rows[(12, "next")]["hotfix"]
        self.assertEqual((held["item"], held["mark"], held["bundle"]), (12, "hot", [12, 9]))
        self.assertEqual(held["revision"], workflow.item_state(self.connection, 12)["revision"])
        self.assertEqual(rows[(9, "next")]["hotfix"]["mark"], "off")
        self.assertEqual(rows[(3, "merging")]["hotfix"]["mark"], "off")
        self.assertNotIn("hotfix", rows[(1, "cancelled")])

    def pr_item(self, n, *lanes):
        """An item whose pull request #n has these `(at, lane)` lane notes (pack sd:7859)."""
        from sd_db import contributions
        from sd_db.writes import add_note

        url = f"https://github.com/example/system/pull/{n}"
        # Past every item the fixture lane names (1 to 12), so a fixture lane row never holds a pull request's item.
        while (self.connection.execute("SELECT max(id) FROM item").fetchone()[0] or 0) < 12:
            create_item(self.connection, kind="task", title="Filler", status="planning", priority=3)
        item = contributions.capture(self.connection, title=f"PR {n}", changes={"pull_url": url}, who="test")["item"]["id"]
        for at, lane in lanes:
            add_note(self.connection, item, "comment", f"PR lane: {lane} · open · {url}", session="contribution-observer",
                     timestamp=at)
        return item, url

    def test_an_item_whose_pull_request_waits_on_review_is_a_pr_row_split_by_who_it_waits_on(self):
        mine, url = self.pr_item(901, ("2026-09-06T09:00:00Z", "awaiting_them"), ("2026-09-06T11:00:00Z", "awaiting_you"))
        theirs, _ = self.pr_item(902, ("2026-09-06T10:00:00Z", "awaiting_them"))
        self.pr_item(903, ("2026-09-06T10:00:00Z", "awaiting_them"), ("2026-09-06T11:00:00Z", "merged"))
        prs = self.doc()["prs"]
        self.assertEqual(prs["error"], "")
        self.assertEqual([(r["item"], r["on"], r["since"], r["waited"]) for r in prs["rows"]],
                         [(mine, "you", "2026-09-06T11:00:00+00:00", 3600), (theirs, "reviewers", "2026-09-06T10:00:00+00:00", 7200)])
        self.assertEqual(prs["rows"][0]["url"], url)

    def test_a_pr_row_says_whether_its_pull_request_is_approved(self):
        """sd:12237: the shadow sync's review decision rides on each PR row; one not read is not approved."""
        from sd_db.writes import upsert_shadow

        approved, url = self.pr_item(920, ("2026-09-06T10:00:00Z", "awaiting_them"))
        waiting, other = self.pr_item(921, ("2026-09-06T10:00:00Z", "awaiting_them"))
        unread, _ = self.pr_item(922, ("2026-09-06T10:00:00Z", "awaiting_them"))
        upsert_shadow(self.connection, tracker="github", url=url, repo="example/system", number=920, kind="pull",
                      state="open", review_decision="approved")
        upsert_shadow(self.connection, tracker="github", url=other, repo="example/system", number=921, kind="pull",
                      state="open", review_decision="review_required")
        self.connection.commit()
        rows = {r["item"]: r["approved"] for r in self.doc()["prs"]["rows"]}
        self.assertEqual(rows, {approved: True, waiting: False, unread: False})

    def test_an_unlinked_pull_request_says_what_the_wait_rests_on(self):
        """sd:8116: the wait runs from GitHub's newest event, marked approximate; a linked one is one row."""
        from sd_db.writes import record_state

        linked, _ = self.pr_item(910, ("2026-09-06T10:00:00Z", "awaiting_them"))
        url = "https://github.com/example/system/pull/911"
        record_state(self.connection, "checkpoint", key="contribution:github:" + url, body={"observation": {
            "operator": {"id": "1", "login": "operator"}, "author": {"id": "1", "login": "someone"},
            "requested_reviewers": [], "reviews": [], "state": "open", "draft": False, "title": "Unlinked 911",
            "observed_at": "2026-09-06T11:30:00Z", "repo": "example/system",
            "events": [{"id": "c", "actor_id": "2", "kind": "comment", "at": "2026-09-06T11:00:00Z"}]}})
        self.connection.commit()
        rows = self.doc()["prs"]["rows"]
        self.assertEqual([(r["item"], r["url"][-3:]) for r in rows], [(linked, "910"), (None, "911")])
        self.assertEqual((rows[1]["on"], rows[1]["waited"], rows[1]["approximate"], rows[1]["stale"]),
                         ("reviewers", 3600, True, False))

    def test_lanes_problems_and_unlinked_pulls_carry_the_repository_key(self):
        # sd:9258 round 2: the page grouped by a name it made from a path; each row now names the repo row's path.
        from sd_db.writes import record_state

        self.connection.execute("UPDATE repo SET remote = ? WHERE path = ?",
                                ("https://github.com/example/system.git", str(self.checkout)))
        upsert_repo(self.connection, "~/example.test/gone", remote="https://github.com/example/gone.git", managed=1)
        url = "https://github.com/example/system/pull/912"
        record_state(self.connection, "checkpoint", key="contribution:github:" + url, body={"observation": {
            "operator": {"id": "1", "login": "operator"}, "author": {"id": "1", "login": "operator"},
            "requested_reviewers": [], "reviews": [], "state": "open", "draft": False, "title": "Unlinked 912",
            "observed_at": "2026-09-06T11:30:00Z", "repo": "example/System", "events": []}})
        self.connection.commit()
        doc = self.doc()
        self.assertEqual(doc["lanes"][0]["key"], str(self.checkout))
        self.assertEqual([p["key"] for p in doc["problems"]], ["~/example.test/gone"])
        self.assertEqual([r["repo"] for r in doc["prs"]["rows"] if r["url"] == url], [str(self.checkout)])

    def unlinked_912(self):
        from sd_db.writes import record_state

        url = "https://github.com/example/system/pull/912"
        record_state(self.connection, "checkpoint", key="contribution:github:" + url, body={"observation": {
            "operator": {"id": "1", "login": "operator"}, "author": {"id": "1", "login": "operator"},
            "requested_reviewers": [], "reviews": [], "state": "open", "draft": False, "title": "Unlinked 912",
            "observed_at": "2026-09-06T11:30:00Z", "repo": "example/System", "events": []}})
        self.connection.commit()
        return [r for r in self.doc()["prs"]["rows"] if r["url"] == url]

    def test_an_unlinked_pull_keeps_its_slug_beside_the_key(self):
        # sd:9258 round 3: the link label is the GitHub slug, never the local path it maps to.
        self.connection.execute("UPDATE repo SET remote = ? WHERE path = ?",
                                ("https://github.com/example/system.git", str(self.checkout)))
        self.assertEqual([(r["repo"], r["slug"]) for r in self.unlinked_912()], [(str(self.checkout), "example/System")])

    def test_an_unlinked_pull_two_checkouts_share_stays_under_its_slug(self):
        # sd:9258 round 3: two registered checkouts of one remote; nothing says which one the pull is for.
        self.connection.execute("UPDATE repo SET remote = ? WHERE path = ?",
                                ("https://github.com/example/system.git", str(self.checkout)))
        upsert_repo(self.connection, "~/example.test/system", remote="git@github.com:example/system.git", managed=0)
        rows = self.unlinked_912()
        self.assertEqual([r["repo"] for r in rows], ["example/System"], "the pull went to one checkout unproven")
        self.assertEqual([r["slug"] for r in rows], ["example/System"])

    def test_an_item_in_the_lane_keeps_its_lane_row_not_a_pr_row(self):
        item, _ = self.pr_item(904, ("2026-09-06T10:00:00Z", "awaiting_them"))
        self.list([*self.entries(), {"item": item, "title": "In the lane", "status": "pending", "expected_head": "e" * 40}])
        self.assertEqual(self.doc()["prs"]["rows"], [])

    def test_a_manual_merge_prepared_entry_waits_on_review_and_a_self_merging_entry_keeps_its_lane(self):
        # pack sd:7859: a manual-merge lane stops `prepared` and a person reviews the PR; an auto-merge lane merges it.
        manual, _ = self.pr_item(905, ("2026-09-06T10:00:00Z", "awaiting_them"))
        auto, _ = self.pr_item(906, ("2026-09-06T10:00:00Z", "awaiting_them"))
        self.list([{"item": manual, "title": "Manual", "status": "prepared", "reason": "queued without --manual; merge by hand",
                    "expected_head": "e" * 40, "finished_at": "2026-09-06T10:00:00Z"},
                   {"item": auto, "title": "Auto", "status": "running", "expected_head": "f" * 40, "id": "e-6",
                    "started_at": "2026-09-06T11:50:00Z", "step": "merge"}])
        self.assertEqual([(r["item"], r["on"]) for r in self.doc()["prs"]["rows"]], [(manual, "reviewers")])

    def test_a_landed_item_keeps_its_lane_row_and_a_cancelled_one_keeps_its_pr_wait(self):
        # sd:7863 (note 46123): LANED missed landed, so a just-merged item read "blocked: PR" until the next sync
        # wrote its merged lane note. A cancelled entry left the pull request open: its wait still shows (review).
        landed, _ = self.pr_item(907, ("2026-09-06T10:00:00Z", "awaiting_them"))
        cancelled, _ = self.pr_item(908, ("2026-09-06T10:00:00Z", "awaiting_them"))
        self.list([{"item": landed, "title": "Landed", "status": "merged", "finished_at": "2026-09-06T11:00:00Z"},
                   {"item": cancelled, "title": "Cancelled", "status": "cancelled", "expected_head": "e" * 40,
                    "finished_at": "2026-09-06T11:00:00Z"}])
        doc = self.doc()
        states = {row.get("item"): row["state"] for row in doc["lanes"][0]["rows"]}
        self.assertEqual((states[landed], states[cancelled]), ("landed", "cancelled"))
        self.assertEqual([row["item"] for row in doc["prs"]["rows"]], [cancelled],
                         "a cancelled entry hid the open pull request's wait")

    def test_a_lane_row_on_a_replaced_pull_request_folds_no_rider(self):
        """sd:14806 (sd:14254 note #135767): a lead's failed lane entry on a replaced draft stands, so its open
        wait on the new pull request is left out of `prs`; Today then folded the old draft's riders under the
        lead by the entry's `pull`. A lane row whose item, or an item it closes, waits on another pull request
        names none, so every rider keeps its row; one on the wait's own pull request keeps it."""
        from sd_db import build

        lead, url = self.pr_item(961, ("2026-09-06T10:00:00Z", "awaiting_them"))
        bundle = {"item": 13, "title": "Bundle", "status": "failed", "step": "prepare", "reason": "gate failed",
                  "expected_head": "c" * 40, "finished_at": "2026-09-06T10:30:00Z", "branch": "build/bundle",
                  "closes": [lead]}
        own = {**bundle, "item": lead, "title": "Lead", "branch": "build/lead", "closes": []}
        for entry in (own, bundle):
            for pull, kept in (("https://github.com/example/system/pull/960", ""), (url, url)):
                with self.subTest(item=entry["item"], pull=pull), \
                        mock.patch.object(build, "pull_url", return_value=pull):
                    self.list([entry])
                    doc = self.doc()
                    row = next(r for r in doc["lanes"][0]["rows"] if r.get("item") == entry["item"])
                    self.assertEqual((row["state"], row["pull"]), ("blocked", kept))
                    self.assertEqual(doc["prs"]["rows"], [], "the lane row stands for the lead")

    def test_a_malformed_item_is_said_and_the_other_pr_rows_still_show(self):
        # sd:7863 (note 46123): pr_waits read every item strictly, so one malformed item emptied the PR rows.
        from sd_db.workflow import capture_task
        from sd_db.writes import set_item_fields

        theirs, _ = self.pr_item(909, ("2026-09-06T10:00:00Z", "awaiting_them"))
        broken = capture_task(self.connection, title="Broken", priority=3, who="test")["item"]["id"]
        set_item_fields(self.connection, broken, fields={"contribution": "not an object"})
        self.connection.commit()
        prs = self.doc()["prs"]
        self.assertEqual([row["item"] for row in prs["rows"]], [theirs])
        self.assertEqual(prs["error"], f"pull-request waits skipped item {broken}: item {broken} has malformed "
                                       "contribution metadata")

    def test_a_pr_wait_read_that_failed_says_so_and_shows_no_rows(self):
        from sd_db import contributions

        with mock.patch.object(contributions, "pr_waits", side_effect=sqlite3.OperationalError("database is locked")):
            prs = self.doc()["prs"]
        self.assertEqual(prs, {"rows": [], "error": "pull-request waits were not read: OperationalError: database is locked"})

    def test_a_riders_read_that_failed_says_so_and_folds_nothing(self):
        # sd:12922 failure table: a failed riders read is no error page and no fold; it says why.
        from sd_db import today

        with mock.patch.object(today, "riders", side_effect=sqlite3.OperationalError("database is locked")):
            riders = self.doc()["riders"]
        self.assertEqual(riders, {"rows": {}, "error": "riders were not read: OperationalError: database is locked"})

    def test_building_reads_the_builder_gate_logs(self):
        running, done = self.doc()["lanes"][0]["rows"][3:5]
        self.assertEqual((running["gate"], running["summary"]), ("running", None))
        self.assertEqual((done["gate"], done["summary"], done["head"]), ("pass", "sd-check pass (check pass)", "d" * 12))

    def test_blocked_names_who_acts_and_why(self):
        prepared, skipped = self.doc()["lanes"][0]["rows"][5:7]
        self.assertEqual((prepared["who"], prepared["reason"]), ("operator", "queued without --manual; merge by hand"))
        self.assertEqual((skipped["who"], skipped["status"]), ("builder", "skipped"))
        # sd:3012 review: Retry and Approve name the entry they act on by its full head.
        self.assertEqual((prepared["head"], prepared["expected_head"]), ("5" * 12, "5" * 40))

    def test_a_merge_held_for_approval_waits_on_reviewers(self):
        # sd:12011: GitHub's protection held the merge for an approving review; reviewers act, not the lane.
        self.list(self.entries() + [{"item": 5, "title": "Held", "status": "failed", "step": "merge",
                                     "code": "approval_required", "expected_head": "f" * 40,
                                     "reason": "waits on review: GitHub's branch protection requires 1 human "
                                               "approval of ffffffffffff; 0 approve it",
                                     "finished_at": "2026-09-06T11:00:00Z"}])
        [held] = [row for row in self.doc()["lanes"][0]["rows"] if row.get("item") == 5]
        self.assertEqual((held["state"], held["who"]), ("blocked", "reviewers"))
        self.assertTrue(held["reason"].startswith("waits on review:"), held["reason"])

    def test_a_merge_held_for_approval_names_its_requested_reviewers(self):
        # sd:12463: the row names the reviewers the pull request requested, or that it requested none.
        held = {"status": "failed", "step": "merge", "code": "approval_required", "expected_head": "f" * 40,
                "reason": "waits on review: 0 approve it", "finished_at": "2026-09-06T11:00:00Z"}
        self.list(self.entries() + [{**held, "item": 5, "title": "Two", "reviewers": ["@reviewer-a", "@reviewer-b"]},
                                    {**held, "item": 6, "title": "None", "reviewers": []}])
        who = {row["item"]: row["who"] for row in self.doc()["lanes"][0]["rows"] if row.get("item") in (5, 6)}
        self.assertEqual(who, {5: "reviewers @reviewer-a, @reviewer-b", 6: "reviewers: none requested"})

    def waiting(self, item, code, **fields):
        """A lane entry that stopped at the merge with `code`."""
        return {"item": item, "title": f"Held {item}", "status": "failed", "step": "merge", "code": code,
                "expected_head": "f" * 40, "reason": f"refused: {code}", "finished_at": "2026-09-06T11:00:00Z", **fields}

    def test_a_merge_its_pull_request_holds_waits_on_the_pr(self):
        """sd:15119: a running check and a missing approval read as a failed merge in Queue and Needs you."""
        self.list(self.entries() + [self.waiting(5, "approval_required", reviewers=["@reviewer-a"]),
                                    self.waiting(6, "ci_pending"), self.waiting(7, "ci_not_passing")])
        doc = self.doc()
        rows = {row["item"]: (row["waits"], row["who"]) for row in doc["lanes"][0]["rows"]
                if row.get("item") in (5, 6, 7) and row["state"] == "blocked"}
        self.assertEqual({item: waits for item, (waits, _) in rows.items()}, {5: True, 6: True, 7: False})
        self.assertEqual((rows[5][1], rows[6][1]), ("reviewers @reviewer-a", "checks"))
        needs = {row["item"]: (row["rank"], row["what"].split(" ", 2)[2]) for row in now_screen.lane_rows(doc["lanes"])}
        self.assertEqual({item: needs[item] for item in (5, 6, 7)},
                         {5: (now_screen.ATTENTION, "waits on PR"), 6: (now_screen.ATTENTION, "waits on PR"),
                          7: (now_screen.FAILED, "blocked at merge")})

    def test_an_entry_held_at_the_merge_shows_the_head_its_retry_merges(self):
        """sd:15387: prepare moved the queued head to one it published, and the retry merges that one. The row showed
        the queued head. `expected_head` stays the queued one, which `lane retry --expected-head` compares."""
        queued, published = "f" * 40, "e" * 40
        cases: dict[int, tuple[dict, str]] = {
            5: ({}, published), 6: ({"status": "cancelled"}, published),  # both resume at the merge
            7: ({"step": "prepare"}, queued), 8: ({"head": "not a commit"}, queued), 9: ({"head": None}, queued)}
        self.list([self.waiting(item, "approval_required", **{"head": published, **fields})
                   for item, (fields, _) in cases.items()])
        doc = self.doc()
        rows = {row["item"]: (row["head"], row["expected_head"]) for row in doc["lanes"][0]["rows"]
                if row["state"] in ("blocked", "cancelled")}
        self.assertEqual(rows, {item: (shown[:12], queued) for item, (_, shown) in cases.items()})
        [need] = [row for row in now_screen.lane_rows(doc["lanes"]) if row["item"] == 5]
        self.assertEqual((need["head"], need["expected_head"]), (published[:12], queued))

    def test_a_new_head_at_the_merge_changes_the_revision(self):
        """sd:15387: the same queued head, prepared again to another one: an Approve of the head the page showed
        must not grant the new one, and `--expected-head` names the queued head alone."""
        revisions = {queue_screen.revision([self.waiting(5, "approval_required", head=head * 40)]) for head in "de"}
        self.assertEqual(len(revisions), 2)

    def test_a_new_blocked_head_changes_the_revision(self):
        # sd:3012 review: a later run that ends blocked at another head leaves the pending order alone, so the
        # revision must read each blocked entry's head too, or Approve would grant a head the page never showed.
        before = self.doc()["lanes"][0]["revision"]
        self.list(self.entries() + [{"item": 5, "title": "Prepared only", "status": "prepared", "reason": "again",
                                     "expected_head": "f" * 40, "finished_at": "2026-09-06T11:00:00Z"}])
        after = self.doc()["lanes"][0]["revision"]
        self.assertNotEqual(before, after)
        self.assertEqual(queue_screen.lane_revision(self.entries()),
                         queue_screen.lane_revision(json.loads(self.fixture.read_text())["entries"]))

    def test_a_done_or_cancelled_items_failed_newest_entry_is_not_blocked(self):
        # sd:5847: the item closed after its newest entry failed; the lane still lists that failure.
        done = self.item("Closed", kind="task", status="done")
        cancelled = self.item("Cancelled", status="done", fields={"completion": {"outcome": "cancelled"}})
        still = self.item("Still open", kind="task")
        failed = {"title": "t", "status": "failed", "step": "merge", "reason": "gate failed",
                  "expected_head": "e" * 40, "finished_at": "2026-09-06T11:00:00Z"}
        self.list([{**failed, "item": item} for item in (done, cancelled, still)])
        doc = self.doc()
        self.assertEqual([row["item"] for row in doc["lanes"][0]["rows"] if row["state"] == "blocked"], [still])
        # Queue has no badge since sd:5921; Today's Lane lamp and Needs you count the blocked entries.
        self.assertEqual(now_screen.lane_summary(doc)["blocked"], 1)
        self.assertEqual([row["item"] for row in now_screen.lane_rows(doc["lanes"])], [still])

    def test_todays_lane_summary_names_each_checkout_whose_lane_was_not_read(self):
        # Review of pack sd:7315: Today's Retry claims a fresh read only for a lane this list leaves out.
        doc = {"lanes": [], "problems": [{"repo": "/repos/pack", "error": "sd-ship gave no answer"}, "malformed"]}
        self.assertEqual(now_screen.lane_summary(doc)["unread_paths"], ["/repos/pack"])

    # sd:3398: a cancelled entry is a row, so Re-queue can name the head the operator cancelled.
    def test_a_cancelled_entry_carries_its_head_and_when_it_was_cancelled(self):
        cancelled = next(row for row in self.doc()["lanes"][0]["rows"] if row["state"] == "cancelled")
        self.assertEqual((cancelled["item"], cancelled["head"], cancelled["expected_head"], cancelled["finished"]),
                         (1, "1" * 12, "1" * 40, "2026-09-06T07:00:00Z"))

    def test_a_cancelled_entry_names_why_only_when_it_was_handed_back(self):
        """pack sd:8601: a row Fix or a conflict rebuild handed back says so; an operator's cancel names nothing."""
        why = "handed back to its builder by Fix (build run r9); it was failed: a blocking finding"
        self.list([{**e, "handed_back": {"run": "r9", "by": "build"}, "reason": why} if e["item"] == 1 else e
                   for e in self.entries()])
        rows = [row for row in self.doc()["lanes"][0]["rows"] if row["state"] == "cancelled"]
        self.assertEqual([(row["item"], row["reason"]) for row in rows], [(1, why)])
        self.list(self.entries())
        rows = [row for row in self.doc()["lanes"][0]["rows"] if row["state"] == "cancelled"]
        self.assertEqual([(row["item"], row["reason"]) for row in rows], [(1, None)])

    def test_a_handed_back_reason_is_its_first_line_as_a_blocked_rows_is(self):
        """pack sd:8615: a hand-back's reason carries the failure it ended, a log tail included; the row took it
        whole, where a blocked row takes its first line."""
        why = "handed back to its builder by a conflict rebuild (build run r9); it was failed: conflict"
        self.list([{**e, "handed_back": {"run": "r9", "by": "build"}, "reason": f"\n{why}\nCONFLICT (content): a.py\n"}
                   if e["item"] == 1 else e for e in self.entries()])
        rows = [row for row in self.doc()["lanes"][0]["rows"] if row["state"] == "cancelled"]
        self.assertEqual([(row["item"], row["reason"]) for row in rows], [(1, why)])

    def test_a_cancelled_entry_that_is_not_its_items_newest_or_is_old_has_no_row(self):
        later = {"item": 1, "title": "Cancelled", "status": "pending", "expected_head": "1" * 40}
        old = {"item": 16, "title": "Cancelled last week", "status": "cancelled", "expected_head": "6" * 40,
               "finished_at": "2026-08-30T07:00:00Z"}
        self.list(self.entries() + [later, old])
        rows = self.doc()["lanes"][0]["rows"]
        self.assertEqual([row["item"] for row in rows if row["state"] == "cancelled"], [])

    def test_a_cancelled_head_is_part_of_the_page_revision(self):
        # Re-queue carries the head the row showed; a later entry cancelled at another head must change the revision.
        before = self.doc()["lanes"][0]["revision"]
        self.list(self.entries() + [{"item": 1, "title": "Cancelled", "status": "cancelled", "expected_head": "f" * 40,
                                     "finished_at": "2026-09-06T08:00:00Z"}])
        self.assertNotEqual(self.doc()["lanes"][0]["revision"], before)

    # sd:3419: `lane move` can list an item's newer entry above its older ones, so its place is not its age.
    def test_after_a_move_an_items_newest_entry_is_its_highest_enqueue_seq_not_its_last_listed(self):
        newer = [{"item": 5, "title": "Prepared only", "status": "prepared", "reason": "again", "expected_head": "f" * 40,
                  "finished_at": "2026-09-06T11:00:00Z", "enqueue_seq": 98},
                 {"item": 1, "title": "Cancelled", "status": "pending", "expected_head": "1" * 40, "enqueue_seq": 99}]
        self.list(newer + numbered(self.entries()))
        rows = self.doc()["lanes"][0]["rows"]
        self.assertEqual([(row["item"], row["expected_head"]) for row in rows if row["state"] == "blocked"],
                         [(5, "f" * 40), (4, "4" * 40)])
        self.assertEqual([row["item"] for row in rows if row["state"] == "cancelled"], [])

    def test_after_a_move_the_page_revision_reads_the_head_of_the_highest_enqueue_seq(self):
        newer = {"item": 5, "title": "Prepared only", "status": "prepared", "reason": "again", "expected_head": "f" * 40,
                 "finished_at": "2026-09-06T11:00:00Z", "enqueue_seq": 99}
        self.list([newer] + numbered(self.entries()))
        before = self.doc()["lanes"][0]["revision"]
        self.list([{**newer, "expected_head": "e" * 40}] + numbered(self.entries()))
        self.assertNotEqual(self.doc()["lanes"][0]["revision"], before)

    def test_without_enqueue_seq_on_every_entry_the_last_listed_entry_is_the_newest(self):
        # The fallback for a pack that writes no `enqueue_seq`: it lists an item's entries oldest first.
        older, newer = {"item": 1, "status": "failed"}, {"item": 1, "status": "cancelled"}
        self.assertIs(queue_screen.newest([older, newer])[1], newer)
        self.assertIs(queue_screen.newest([{**older, "enqueue_seq": 7}, newer])[1], newer)
        moved = [{**newer, "enqueue_seq": 7}, {**older, "enqueue_seq": 2}]
        self.assertIs(queue_screen.newest(moved)[1], moved[0])

    def test_a_pack_whose_retry_takes_a_cancelled_entry_offers_requeue(self):
        doc = self.doc()
        self.assertEqual((doc["requeue"], doc["requeue_off"]), (True, None))

    def test_a_pack_whose_retry_takes_no_cancelled_entry_leaves_requeue_off_with_its_reason(self):
        # Before pack sd:3389, `lane retry --help` does not name a cancelled entry.
        with mock.patch.dict(os.environ, {"QUEUE_OLD_REQUEUE": "1"}):
            doc = self.doc()
        self.assertEqual((doc["retry"], doc["requeue"]), (True, False))
        self.assertIn("sd:3389", doc["requeue_off"])

    def test_a_failed_help_probe_leaves_requeue_off_as_unknown_not_as_absent(self):
        with mock.patch.dict(os.environ, {"QUEUE_NO_RETRY": "1"}):
            doc = self.doc()
        self.assertIs(doc["requeue"], False)
        self.assertIn("exited 2", doc["requeue_off"])
        self.assertIn("invalid choice", doc["requeue_off"])

    def test_landed_today_carries_the_pull_request_and_merge_commit(self):
        landed = self.doc()["lanes"][0]["rows"][-1]
        self.assertEqual((landed["pr"], landed["commit"]), ("161", self.merged[:12]))

    def test_a_merge_commits_pull_request_is_read_from_git_once(self):
        # A commit's subject never changes, so the next read asks git nothing for it.
        run = subprocess.run
        with mock.patch.object(queue_screen.subprocess, "run", side_effect=run) as runs:
            first, second = self.doc(), self.doc()
        logs = [call for call in runs.call_args_list if call.args[0][:1] == ["git"] and "log" in call.args[0]]
        self.assertEqual(len(logs), 1)
        self.assertEqual(first["lanes"][0]["rows"][-1]["pr"], second["lanes"][0]["rows"][-1]["pr"])

    def test_a_subject_git_could_not_read_is_asked_again(self):
        missing = str(Path(self.tmp.name) / "no-checkout")
        run = subprocess.run
        with mock.patch.object(queue_screen.subprocess, "run", side_effect=run) as runs:
            self.assertEqual((queue_screen._pr(missing, self.merged), queue_screen._pr(missing, self.merged)), (None, None))
        self.assertEqual(len(runs.call_args_list), 2)

    def test_the_header_reads_load_and_gate_slots(self):
        doc = self.doc()
        self.assertEqual(doc["gates"], {"running": 1, "cap": 4, "waiting": 0})
        self.assertEqual(set(doc["load"]), {"load1", "load5", "load15", "trend"})
        self.assertIn("next item boundary", doc["edits"])

    def test_a_failed_entry_shows_its_status_step_and_the_first_line_of_its_reason(self):
        # sd:3012: older failed history drops off after `BLOCKED_DAYS`; a reason shows its first line only.
        self.list(self.entries() + [
            {"item": 14, "title": "Failed this morning", "status": "failed", "step": "merge",
             "reason": "merge refused: required check pending\n  sd/local-gate: queued", "finished_at": "2026-09-06T06:00:00Z"},
            {"item": 15, "title": "Failed four days ago", "status": "failed", "step": "prepare", "reason": "gate failed",
             "finished_at": "2026-09-02T11:00:00Z"}])
        blocked = [row for row in self.doc()["lanes"][0]["rows"] if row["state"] == "blocked"]
        self.assertEqual([row["item"] for row in blocked], [5, 4, 14])
        failed = blocked[2]
        self.assertEqual((failed["status"], failed["step"], failed["reason"]),
                         ("failed", "merge", "merge refused: required check pending"))

    def test_a_pack_with_lane_retry_offers_it_and_names_the_repos_merge_setting(self):
        doc = self.doc()
        self.assertEqual((doc["retry"], doc["lanes"][0]["runner_merge"]), (True, "manual"))
        self.assertIn(["lane", "retry", "--help"], self.calls())

    def test_a_pack_without_lane_retry_hides_it(self):
        # Before the pack carries sd:3254 its argparse refuses `retry`; the page offers neither button.
        with mock.patch.dict(os.environ, {"QUEUE_NO_RETRY": "1"}):
            self.assertIs(self.doc()["retry"], False)

    def test_a_pack_whose_retry_takes_no_expected_head_hides_it(self):
        # Before pack sd:3268, retry cannot check the head the page showed; the page offers neither button.
        with mock.patch.dict(os.environ, {"QUEUE_OLD_RETRY": "1"}):
            self.assertIs(self.doc()["retry"], False)

    def test_a_lane_that_cannot_be_listed_is_named_not_dropped(self):
        self.fixture.write_text("not json")
        doc = self.doc()
        self.assertEqual((doc["lanes"], [p["repo"] for p in doc["problems"]]), ([], [str(self.checkout)]))

    def test_a_failed_prepare_names_the_lanes_code_next_action_and_whether_it_retries(self):
        row = self.failed()
        self.assertEqual(row["failure"], {"code": "review_blocking", "retryable": False, "next_action":
                                          "Run `sd-ship adjudicate --item 14` to print each blocking finding in full; fix them."})
        # A log outside the lane's logs, or one that holds no answer, is not read: no failure, never a guess.
        self.assertEqual(self.failed(answer="")["failure"], {})
        self.assertEqual(self.failed(answer='{"ok": false, "error": "cut sh')["failure"], {})
        self.assertEqual(self.failed(prepare_log="/elsewhere/prepare-14.log")["failure"], {})

    def test_a_failed_entry_names_the_log_of_the_step_that_failed(self):
        """pack sd:8601: a merge failure's log is its merge log; Fix sent the prepare log of a prepare that passed."""
        self.assertEqual(self.failed()["log"], f"{self.lane}/logs/prepare-14-20260906T100000.log")
        merge = self.failed(step="merge", merge_log=f"{self.lane}/logs/merge-14.log")
        self.assertEqual((merge["log"], merge["failure"]), (f"{self.lane}/logs/merge-14.log", {}))
        self.assertIsNone(self.failed(step="merge")["log"])

    def test_a_merge_failure_names_the_code_the_lane_recorded(self):
        """pack sd:9303: a merge refused as `member_cancelled_alone` read as a generic merge failure: the page
        reads prepare's log alone. The entry's own code answers where no log does."""
        merge = self.failed(step="merge", merge_log=f"{self.lane}/logs/merge-14.log", code="member_cancelled_alone")
        self.assertEqual(merge["failure"], {"code": "member_cancelled_alone"})

    def test_a_failed_entry_says_whether_its_worktree_still_holds_the_head_it_failed_at(self):
        self.assertIs(self.failed()["unchanged"], True)
        # Another host's worktree is not read here: unknown, not unchanged.
        self.assertIsNone(self.failed(enqueued_on="elsewhere")["unchanged"])
        self.assertIsNone(self.failed(worktree=str(self.checkout / "gone"))["unchanged"])
        git(self.checkout, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "--allow-empty",
            "-m", "the builder's fix")
        self.assertIs(self.failed()["unchanged"], False)

    def test_an_entry_held_at_the_merge_reads_its_worktree_against_the_head_its_retry_merges(self):
        """sd:15387: prepare's rewrite moved the worktree off the queued head, so the row said Retry is refused."""
        git(self.checkout, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "--allow-empty",
            "-m", "prepared")
        published = git(self.checkout, "rev-parse", "HEAD")
        self.assertIs(self.failed(step="merge", head=published)["unchanged"], True)
        self.assertIs(self.failed(head=published)["unchanged"], False)  # stopped before its merge: the queued head

    def test_a_merge_at_head_is_read_locally_bounded_and_read_only(self):
        """Round 1 of pack sd:8584: rows() runs on every page read, so `_unchanged` reads local git under GIT_SECONDS.
        It never asks the pack's `at_head`, whose catch-up check runs ls-remote, fetch and merge-tree."""
        def commit(*args):
            git(self.checkout, "-c", "user.name=t", "-c", "user.email=t@example.test", *args)
        commit("checkout", "-q", "-b", "side")
        commit("commit", "-q", "--allow-empty", "-m", "base moved")
        commit("checkout", "-q", "main")
        commit("merge", "-q", "--no-ff", "-m", "catch up", "side")
        ran, real = [], subprocess.run

        def watched(argv, *args, **kwargs):
            ran.append((list(argv), kwargs.get("timeout")))
            return real(argv, *args, **kwargs)
        lane = mock.Mock(side_effect=AssertionError("the page asked the pack's lane module"))

        def unchanged():
            with mock.patch.object(queue_screen, "pack_module", lane), \
                    mock.patch.object(queue_screen.subprocess, "run", watched):
                return self.failed()["unchanged"]
        self.assertIs(unchanged(), True)  # a catch-up merge whose first parent is the head
        commit("commit", "-q", "--allow-empty", "-m", "the builder's fix")
        commit("checkout", "-q", "side")
        commit("commit", "-q", "--allow-empty", "-m", "base moved again")
        commit("checkout", "-q", "main")
        commit("merge", "-q", "--no-ff", "-m", "catch up again", "side")
        self.assertIs(unchanged(), False)  # a merge on top of the builder's own commit
        git_calls = [(argv, timeout) for argv, timeout in ran if argv[0] == "git" and str(self.checkout) in argv]
        self.assertTrue(git_calls)
        for argv, timeout in git_calls:
            self.assertFalse({"ls-remote", "fetch", "merge-tree", "merge", "push"} & set(argv), argv)
            self.assertEqual(timeout, queue_screen.GIT_SECONDS, argv)
        lane.assert_not_called()

    def test_a_blocked_entry_no_build_run_holds_offers_no_fix_and_says_why(self):
        self.assertEqual(self.failed()["fix"], {"allowed": False, "reason": "no build run holds branch main; send the "
                                                                            "finding to the session that enqueued it"})


class TheMove(Lane, BrowserSession):
    """`/api/queue/move` runs one lane verb, and only under the page's session, CSRF and Origin."""

    def revision(self):
        return queue_screen.revision(json.loads(self.fixture.read_text())["entries"])

    def lane_revision(self):
        return queue_screen.lane_revision(json.loads(self.fixture.read_text())["entries"])

    def move(self, action="up", item=12, head=None, **headers):
        payload = {"repo": str(self.checkout), "item": item, "action": action, "revision": self.revision()}
        if head is not None:
            payload["head"] = head
        return self.post("/api/queue/move", payload, **headers)

    def test_a_move_drops_the_shared_document_so_the_next_read_is_fresh(self):
        """pack sd:10077: the read after the page's own write shows it, not the document shared before it."""
        queue_screen.shared(self.connection, now=NOW)
        status, _, _ = self.move("up")
        self.assertEqual(status, 200)
        self.list([entry for entry in self.entries() if entry["item"] != 12])
        rows = queue_screen.shared(self.connection, now=NOW)["lanes"][0]["rows"]
        self.assertNotIn(12, [row.get("item") for row in rows])

    def test_a_reorder_calls_exactly_lane_move_with_the_item_place_and_revision(self):
        status, _, answer = self.move("up")
        self.assertEqual((status, answer["ok"]), (200, True))
        self.assertEqual(self.calls(), [["-C", str(self.checkout), "lane", "list"],
                                        ["-C", str(self.checkout), "lane", "move", "12", "up", "--expected-revision", self.lane_revision()]])

    def test_top_hold_and_release_call_their_verbs_with_the_revision(self):
        for action, verb in (("top", ["move", "12", "top"]), ("hold", ["hold", "12"]), ("release", ["release", "12"])):
            self.log.write_text("")
            status, _, _ = self.move(action)
            self.assertEqual((status, self.calls()[-1]),
                             (200, ["-C", str(self.checkout), "lane", *verb, "--expected-revision", self.lane_revision()]))

    def test_a_verb_that_refuses_a_stale_revision_asks_the_page_to_read_again(self):
        with mock.patch.dict(os.environ, {"QUEUE_REFUSE": "the queue changed since revision x", "QUEUE_CODE": "stale_revision"}):
            status, _, answer = self.move("hold")
        self.assertEqual((status, answer.get("reload")), (409, True), answer)

    def test_cancel_calls_exactly_lane_cancel_with_the_item_and_revision(self):
        # sd:3284: `lane cancel` also releases a running entry (pack sd:3282), so a Cancel the page showed on a
        # pending row must not land after the runner claimed it: the verb checks the revision under its lock.
        status, _, answer = self.move("cancel", item=9)
        self.assertEqual((status, answer["ok"], answer["action"]), (200, True, "cancel"))
        self.assertEqual(self.calls(), [["-C", str(self.checkout), "lane", "list"],
                                        ["-C", str(self.checkout), "lane", "cancel", "9", "--expected-revision",
                                         self.lane_revision()]])

    def test_a_refused_cancel_is_the_answer(self):
        with mock.patch.dict(os.environ, {"QUEUE_REFUSE": "sd:9 has no pending entry in this lane"}):
            status, _, answer = self.move("cancel", item=9)
        self.assertEqual((status, answer["error"]), (400, "sd:9 has no pending entry in this lane"))

    def test_retry_calls_exactly_lane_retry_with_the_item_and_its_head(self):
        status, _, answer = self.move("retry", item=4, head="4" * 40)
        self.assertEqual((status, answer["ok"], answer["action"]), (200, True, "retry"))
        self.assertEqual(self.calls(), [["-C", str(self.checkout), "lane", "list"],
                                        ["-C", str(self.checkout), "lane", "retry", "4", "--expected-head", "4" * 40]])

    def test_approve_calls_lane_retry_with_its_head_and_manual(self):
        status, _, answer = self.move("approve", item=5, head="5" * 40)
        self.assertEqual((status, answer["ok"], answer["action"]), (200, True, "approve"))
        self.assertEqual(self.calls()[-1],
                         ["-C", str(self.checkout), "lane", "retry", "5", "--expected-head", "5" * 40, "--manual"])

    REASON = "a.py:1 reads the value the finding says is missing"

    def shown(self):
        """The review key item 14's row showed, as the page read it."""
        return next(row for row in queue_screen.document(self.connection, now=NOW)["lanes"][0]["rows"]
                    if row.get("item") == 14).get("review")

    def reject(self, item=14, reason=REASON, head=None, review=None):
        review = review or self.shown() or "0" * 16
        self.log.write_text("")
        return self.post("/api/queue/move", {"repo": str(self.checkout), "item": item, "action": "reject",
                                             "revision": self.revision(), "head": head or self.merged, "reason": reason,
                                             "review": review})

    def test_reject_rebuts_each_blocking_finding_then_queues_the_entry_again(self):
        """sd:9966: Reject and enqueue records a rebuttal of every lane review blocker, then lane retry."""
        self.failed()
        self.log.write_text("")
        status, _, answer = self.reject()
        self.assertEqual((status, answer["ok"], answer["action"]), (200, True, "reject"), answer)
        calls = self.calls()
        adjudicate = ["-C", str(self.checkout), "adjudicate", "--item", "14", "--expected-head", self.merged, "--json"]
        self.assertEqual(calls[:2], [["-C", str(self.checkout), "lane", "list"], adjudicate])
        self.assertEqual(calls[2][:len(adjudicate) + 1], [*adjudicate, "--dispositions-file"])
        self.assertEqual(calls[3:], [["-C", str(self.checkout), "lane", "retry", "14", "--expected-head", self.merged]])
        filled = json.loads(Path(f"{self.log}.dispositions").read_text())
        self.assertEqual([(row["response_disposition"], row["reason"]) for row in filled["findings"]],
                         [("rebutted", self.REASON)])
        self.assertEqual(filled["bindings"], {"head": "h"})

    def test_reject_keeps_a_carried_rebuttal_and_rebuts_only_the_open_findings(self):
        """Review of sd:12740: adjudicate's template fills in the rebuttal a repeat carries. Reject wrote the
        reason typed for the new blocker over it; the dialog prints, and Reject rebuts, the open rows alone."""
        self.rejects_beside_a_carried("rebutted")

    def test_reject_keeps_a_carried_park(self):
        """sd:15526: a park carries too, and Reject typed its reason over it, so the park read as a rebuttal."""
        self.rejects_beside_a_carried("parked")

    def rejects_beside_a_carried(self, ruling):
        carried = "Carried from the review of abc: an older reason"
        with mock.patch.dict(os.environ, {"QUEUE_DIGEST": "f1 f2", "QUEUE_CARRIED": "f1", "QUEUE_CARRIED_AS": ruling,
                                          "QUEUE_RAW": '{"path": "a.py", "summary": "wrong @D"}'}):
            self.caught_up({"reviewed_head": self.merged, "finding_digests": ["f1", "f2"], "findings": FOUND * 2})
            queue_screen.forget()
            row = next(row for row in queue_screen.document(self.connection, now=NOW)["lanes"][0]["rows"]
                       if row.get("item") == 14)
            self.assertEqual(row["review_findings"], ['{"path": "a.py", "summary": "wrong f2"}'])
            status, _, answer = self.reject()
        self.assertEqual(status, 200, answer)
        filled = json.loads(Path(f"{self.log}.dispositions").read_text())
        self.assertEqual([(row["response_disposition"], row["reason"]) for row in filled["findings"]],
                         [(ruling, carried), ("rebutted", self.REASON)])

    def caught_up(self, answer):
        """Item 14's prepare merged main onto the queued head, then its review blocked at that merge."""
        self.failed(answer=json.dumps({"ok": False, "workflow": {"blocker": {"code": "review_blocking"}}, **answer}))
        self.log.write_text("")

    def test_reject_adjudicates_at_the_reviewed_head_and_retries_at_the_queued_one(self):
        """sd:9966 review: a catch-up moved the head before the review blocked; adjudicate refused the queued one."""
        reviewed = "e" * 40
        self.caught_up({"reviewed_head": reviewed, "finding_digests": ["f1"], "findings": FOUND})
        status, _, answer = self.reject()
        self.assertEqual(status, 200, answer)
        calls = self.calls()
        self.assertEqual(calls[1], ["-C", str(self.checkout), "adjudicate", "--item", "14", "--expected-head", reviewed,
                                    "--json"])
        self.assertEqual(calls[-1], ["-C", str(self.checkout), "lane", "retry", "14", "--expected-head", self.merged])

    def test_an_older_answer_naming_no_review_offers_no_reject_and_refuses_one(self):
        """An answer from before `reviewed_head` and `finding_digests` binds no review: nothing to reject."""
        for answer in ({"workflow": {"blocker": {"code": "review_blocking"}, "next_action":
                                     f"Run `sd-ship adjudicate --item 14 --expected-head {'d' * 40} --json`."}},
                       {"reviewed_head": "d" * 40}, {"finding_digests": ["f1"]},
                       {"reviewed_head": "d" * 40, "finding_digests": ["f1", "f2"], "findings": FOUND}):
            with self.subTest(answer=answer):
                self.caught_up(answer)
                self.assertIsNone(self.shown())
                status, _, said = self.reject()
                self.assertEqual(status, 400, said)
                self.assertEqual(self.calls(), [["-C", str(self.checkout), "lane", "list"]])

    SIX = [{"severity": "high", "path": f"b{n}.py", "line": n, "summary": f"cut {n}...", "text": f"finding {n} whole"}
           for n in range(1, 7)]

    def test_a_review_blocked_row_names_every_finding_its_review_key_covers_in_full(self):
        """sd:9966 review round 6: six blockers; the refusal's text names five, and Reject rebuts all six."""
        answer = json.dumps({"ok": False, "workflow": {"blocker": {"code": "review_blocking"}},
                             "reviewed_head": self.merged, "finding_digests": SIX_DIGESTS, "findings": self.SIX})
        with mock.patch.dict(os.environ, SIX_LIVE):
            row = self.failed(answer=answer)
        self.assertEqual(row["review_findings"], [json.dumps({"line": n, "path": f"b{n}.py", "severity": "high",
                                                              "summary": f"finding {n} whole"}) for n in range(1, 7)])
        self.assertIsNotNone(row["review"])
        with mock.patch.dict(os.environ, {**SIX_LIVE, "QUEUE_RAW": SIX_LIVE["QUEUE_RAW"].replace("whole", "other")}):
            other = self.failed(answer=answer)
        self.assertNotEqual(other["review"], row["review"])  # the key binds the text the page shows

    def test_reject_refuses_a_review_other_than_the_one_the_page_showed(self):
        """sd:9966 review round 2: a newer prepare log names other findings than the page showed."""
        self.failed()
        seen = self.shown()
        self.caught_up({"reviewed_head": self.merged, "finding_digests": ["f2"], "findings": FOUND})
        status, _, answer = self.reject(review=seen)
        self.assertEqual(status, 409, answer)
        # The template is read, which writes nothing; no rebuttal is recorded and nothing is queued.
        self.assertEqual([call for call in self.calls() if "--dispositions-file" in call or "retry" in call], [])

    def test_reject_refuses_a_review_refreshed_at_the_same_head_since_the_lanes_run(self):
        """sd:9966 review round 2: the review at that head was run again; its findings are not the ones shown."""
        self.failed()
        with mock.patch.dict(os.environ, {"QUEUE_DIGEST": "f9"}):
            status, _, answer = self.reject()
        self.assertEqual(status, 409, answer)
        self.assertFalse(Path(f"{self.log}.dispositions").exists())
        self.assertNotIn("--dispositions-file", [word for call in self.calls() for word in call])

    def test_reject_refuses_an_entry_no_review_blocked_before_any_verb(self):
        self.failed(answer=json.dumps({"ok": False, "workflow": {"blocker": {"code": "merge_conflict"}}}))
        self.log.write_text("")
        status, _, answer = self.reject()
        self.assertEqual(status, 400, answer)
        self.assertIn("review", answer["error"])
        self.assertEqual(self.calls(), [["-C", str(self.checkout), "lane", "list"]])

    def test_reject_refuses_another_head_or_no_reason_before_any_verb(self):
        self.failed()
        for reason, head in (("", None), ("  \n ", None), ("x" * 4097, None), (self.REASON, "f" * 40)):
            self.log.write_text("")
            status, _, _ = self.reject(reason=reason, head=head)
            self.assertEqual(status, 400)
            self.assertEqual([c for c in self.calls() if "adjudicate" in c], [])

    def test_reject_is_off_and_refused_for_a_checkout_another_host_enqueued(self):
        """sd:9966 review round 3: the hub prepared a satellite's entry in a lane worktree it removed; the entry's
        worktree is the satellite's, which adjudicate cannot open here."""
        for extra in ({"enqueued_on": "satellite-1"}, {"worktree": str(self.checkout / "gone")}):
            with self.subTest(extra=extra):
                self.assertIsNone(self.failed(**extra)["review"])
                status, _, answer = self.reject(review="0" * 16)
                self.assertEqual(status, 400, answer)
                self.assertIn("another host", answer["error"])
                self.assertEqual(self.calls(), [["-C", str(self.checkout), "lane", "list"]])

    def test_a_retry_that_fails_after_the_rebuttal_says_the_rebuttal_is_recorded(self):
        """sd:9966 review round 3: adjudicate recorded the rebuttal, then lane retry refused, met a stale head or
        gave no answer; each answer says the rebuttal stays and a later retry clears the review with it."""
        for env, code in (({"QUEUE_RETRY_REFUSE": "cannot publish the branch"}, 400),
                          ({"QUEUE_RETRY_REFUSE": "moved", "QUEUE_CODE": "stale_head"}, 409),
                          ({"QUEUE_CRASH": "hub gone"}, 502)):
            with self.subTest(env=env):
                self.failed()
                with mock.patch.dict(os.environ, env):
                    status, _, answer = self.reject()
                self.assertTrue(Path(f"{self.log}.dispositions").exists())
                self.assertEqual((status, answer.get("rebutted")), (code, True), answer)
                self.assertIn("rebuttal is recorded", answer["error"])
                Path(f"{self.log}.dispositions").unlink()

    def test_a_row_says_whether_its_review_holds_dispositions(self):
        """sd:9966 round 8: adjudicate's template, read only, says; a template that cannot say reads as not known."""
        for env, held in (({}, False), ({"QUEUE_RECORDED": "7"}, True), ({"QUEUE_OLD_TEMPLATE": ""}, None)):
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                row = self.failed()
                self.assertIs(row["held"], held)
                self.assertIsNotNone(row["review"])
        self.assertIsNone(self.failed(enqueued_on="satellite-1")["held"])

    def test_a_second_build_over_an_unchanged_failed_row_runs_no_adjudicate(self):
        """sd:10814: a failed row's review moves only with its entry; a build asked adjudicate on every poll."""
        first = self.failed()
        self.log.write_text("")
        again = next(row for row in queue_screen.document(self.connection, now=NOW)["lanes"][0]["rows"]
                     if row.get("item") == 14)
        self.assertEqual([c for c in self.calls() if "adjudicate" in c], [])
        self.assertEqual(again["review"], first["review"])
        log = Path(again["log"])
        os.utime(log, ns=(log.stat().st_atime_ns, log.stat().st_mtime_ns + 1))  # a retry's new prepare log
        queue_screen.document(self.connection, now=NOW)
        self.assertEqual(len([c for c in self.calls() if "adjudicate" in c]), 1)

    def adjudicated(self):
        return [c for c in self.calls() if "adjudicate" in c]

    def rebuild(self):
        return next(row for row in queue_screen.document(self.connection, now=NOW)["lanes"][0]["rows"]
                    if row.get("item") == 14)

    def test_a_refused_adjudicate_is_kept_as_an_answered_one(self):
        """sd:10997: only an answer that exited 0 was kept, so an entry whose adjudicate refused ("item belongs
        to a different branch") ran it again on every load. A refusal is an answer; no answer is asked again."""
        with mock.patch.dict(os.environ, {"QUEUE_TEMPLATE_REFUSE": "item belongs to a different branch"}):
            self.assertIsNone(self.failed()["review"])
            self.assertEqual(len(self.adjudicated()), 1)
            self.log.write_text("")
            self.assertIsNone(self.rebuild()["review"])
            self.assertEqual(self.adjudicated(), [])
        with mock.patch.dict(os.environ, {"QUEUE_TEMPLATE_CRASH": "hub gone"}):
            self.failed()
            self.log.write_text("")
            self.rebuild()
            self.assertEqual(len(self.adjudicated()), 1, "a template that gave no answer is asked again")

    def test_a_retryable_adjudicate_refusal_is_asked_again(self):
        """sd:10997 review: a hub outage is a refusal the lane marks retryable; kept, it left Reject off
        after the hub came back. Only a refusal that says it is not retryable is kept."""
        for env in ({"QUEUE_TEMPLATE_CODE": "hub_unavailable", "QUEUE_TEMPLATE_RETRYABLE": "true"},
                    {"QUEUE_TEMPLATE_RETRYABLE": "null"}):
            with self.subTest(env=env):
                with mock.patch.dict(os.environ, {"QUEUE_TEMPLATE_REFUSE": "the sd hub is unreachable", **env}):
                    self.assertIsNone(self.failed()["review"])
                self.log.write_text("")
                self.assertIsNotNone(self.rebuild()["review"], "the hub answered again: Reject is back")
                self.assertEqual(len(self.adjudicated()), 1)

    def test_a_kept_refusal_is_asked_again_after_its_time(self):
        """sd:10997 review, the class: a refusal says `retryable: false` for an outage too (a locked store, a
        failed read is a plain refusal), so no refusal is kept for good: after `REFUSAL_SECONDS` it is asked
        again, and Reject is back once the command answers."""
        with mock.patch.dict(os.environ, {"QUEUE_TEMPLATE_REFUSE": "database is locked"}):
            self.assertIsNone(self.failed()["review"])
        self.log.write_text("")
        self.assertIsNone(self.rebuild()["review"])
        self.assertEqual(self.adjudicated(), [], "inside its time the refusal is kept")
        later = time.monotonic() + queue_screen.REFUSAL_SECONDS + 1
        with mock.patch.object(queue_screen.time, "monotonic", return_value=later):
            self.assertIsNotNone(self.rebuild()["review"], "the command answered again: Reject is back")
        self.assertEqual(len(self.adjudicated()), 1)
        self.log.write_text("")
        with mock.patch.object(queue_screen.time, "monotonic", return_value=later + 86400):
            self.assertIsNotNone(self.rebuild()["review"])
        self.assertEqual(self.adjudicated(), [], "an answer that exited 0 is kept past any time")

    def test_only_the_newest_entry_of_an_item_runs_adjudicate(self):
        """sd:10997: an older failed entry superseded by a newer one offers no Reject; it asks nothing."""
        self.failed()
        newer = {**json.loads(self.fixture.read_text())["entries"][-1]}
        older = {**newer, "finished_at": "2026-09-06T09:00:00Z", "prepare_log": str(self.lane / "logs" / "old.log")}
        (self.lane / "logs" / "old.log").write_text(Path(newer["prepare_log"]).read_text())
        entries = json.loads(self.fixture.read_text())["entries"][:-1]
        self.list(numbered(entries + [older, newer]))
        queue_screen.forget()
        self.log.write_text("")
        self.rebuild()
        self.assertEqual(len(self.adjudicated()), 1)

    def test_an_adjudication_or_review_rerun_from_the_cli_reads_the_review_again(self):
        """sd:10814 lead review: the kept fields outlived a CLI adjudication and a review run again at the same
        head, so Retry and Reject stood on a review that had moved. Each writes a `ship` checkpoint."""
        def build():
            return next(row for row in queue_screen.document(self.connection, now=NOW)["lanes"][0]["rows"]
                        if row.get("item") == 14)

        def adjudicated():
            return [c for c in self.calls() if "adjudicate" in c]
        self.assertIs(self.failed()["held"], False)
        for key, env, want in (("ship-adjudication:" + "a" * 64, {"QUEUE_RECORDED": "7"}, ("review", True)),
                               ("ship:" + "b" * 64, {"QUEUE_DIGEST": "f9"}, (None, None))):
            with self.subTest(key=key[:20]):
                self.log.write_text("")
                with mock.patch.dict(os.environ, env):
                    build()
                    self.assertEqual(adjudicated(), [], "unchanged: kept")
                    self.connection.execute("INSERT INTO state(kind, key, timestamp, body) "
                                            "VALUES ('checkpoint', ?, ?, '{}')", (key, NOW))
                    self.connection.commit()
                    row = build()
                self.assertEqual(len(adjudicated()), 1)
                self.assertEqual(("review" if row["review"] else None, row["held"]), want)

    def test_a_review_run_again_at_the_same_head_offers_retry_not_reject(self):
        """sd:9966 lane review: the review at that head ran again with other findings; the prepare log still
        names the old ones, so Reject would rebut findings no longer there. Retry reads the live review."""
        with mock.patch.dict(os.environ, {"QUEUE_DIGEST": "f9"}):
            row = self.failed()
        self.assertEqual((row["review"], row["review_findings"], row["held"]), (None, [], None))

    #: A blocking finding whole, as adjudicate's template carries it: its evidence and each site of its class.
    CITED = json.dumps({"severity": "high", "path": "a.py", "line": 1, "summary": "wrong",
                        "evidence": "a.py:1 reads <b>x</b> unset", "instances": ["a.py:1", "b.py:9"]})

    def test_a_review_blocked_row_shows_each_findings_evidence_and_sites(self):
        """sd:9966 review: Reject rebuts a blocker; the operator sees what it cites, not only its summary."""
        with mock.patch.dict(os.environ, {"QUEUE_RAW": self.CITED}):
            row = self.failed()
        self.assertEqual(row["review_findings"], [json.dumps(json.loads(self.CITED), sort_keys=True)])

    def test_reject_refuses_findings_other_than_the_ones_the_dialog_showed(self):
        """sd:9966 class pass: the dialog's lines and the rebuttal come from one read of adjudicate's template.
        A template that names another failing input, site, path or summary under the digests the log binds
        is not the review the page showed: nothing is rebutted."""
        cited = json.loads(self.CITED)
        for name, other in (("evidence", {"evidence": "b.py:9 reads y unset"}), ("sites", {"instances": ["c.py:3"]}),
                            ("no sites", {"instances": None}), ("path", {"path": "c.py"}), ("line", {"line": 2}),
                            ("severity", {"severity": "medium"}), ("summary", {"summary": "another defect"})):
            with self.subTest(name):
                with mock.patch.dict(os.environ, {"QUEUE_RAW": self.CITED}):
                    self.failed()
                    seen = self.shown()
                raw = {key: value for key, value in {**cited, **other}.items() if value is not None}
                with mock.patch.dict(os.environ, {"QUEUE_RAW": json.dumps(raw)}):
                    status, _, answer = self.reject(review=seen)
                self.assertEqual(status, 409, answer)
                self.assertFalse(Path(f"{self.log}.dispositions").exists())
                self.assertNotIn("retry", [word for call in self.calls() for word in call])

    def test_findings_that_differ_only_in_whitespace_print_apart(self):
        """sd:9966 lead review: the dialog is HTML, which folds a run of spaces and shows a no-break or zero-width
        space as nothing or a space, so two findings could read alike. Each prints apart and still as its JSON."""
        def fold(text):
            return re.sub(r"\s+", " ", re.sub("[\u200b-\u200d\u2060\ufeff]", "", text))  # what HTML shows
        base = {"summary": "a b", "path": "x.py"}
        for other in ("a  b", "a\u00a0b", "a\u200bb", " a b", "a b ", "a\u2028b"):
            with self.subTest(other=other):
                line = queue_screen._line({**base, "summary": other})
                self.assertNotEqual(fold(line), fold(queue_screen._line(base)))
                self.assertEqual(json.loads(line), {**base, "summary": other})

    def test_findings_that_read_alike_print_apart_as_their_own_json(self):
        """sd:10246: a character past U+FFFF printed as five hex digits, `\\ue0001`, which reads back as U+E000 and
        a "1": the dialog showed another finding than the one Reject rebuts. A homoglyph or a combining mark printed
        raw, so two findings read alike. Every line is ASCII and reads back as its own finding."""
        base = {"summary": "cafe", "path": "x.py"}
        others = ("caf\u00e9", "cafe\u0301", "c\u0430fe", "cafe\U000e0001", "cafe\ue000" + "1", "cafe\U0001f600")
        lines = [queue_screen._line({**base, "summary": text}) for text in others]
        for text, line in zip(others, lines, strict=True):
            with self.subTest(text=text):
                self.assertTrue(line.isascii(), line)
                self.assertEqual(json.loads(line), {**base, "summary": text})
        self.assertEqual(len(set(lines)), len(others))

    def test_a_finding_that_is_no_object_offers_no_reject_and_refuses_one(self):
        """sd:9966 class pass: a finding that is no object names nothing the page can print; its row binds no
        review. Any object prints whole (`_line`), whatever its fields hold."""
        for other in ("a finding", ["a.py"], {}, 7, None):
            with self.subTest(other=other), mock.patch.dict(os.environ, {"QUEUE_RAW": json.dumps(other)}):
                self.assertEqual((self.failed()["review"], self.failed()["review_findings"]), (None, []))
                status, _, answer = self.reject(review="0" * 16)
                self.assertIn(status, (400, 409), answer)
                self.assertFalse(Path(f"{self.log}.dispositions").exists())

    def test_two_findings_never_print_as_one_line(self):
        """sd:9966 review round 3 class (queue_screen.py:376, :383, :384): the dialog printed a finding lossily, so
        another failing input or affected path read the same, and Reject rebutted what the operator never saw."""
        base = {"severity": "high", "path": "a.py", "line": 1, "summary": "wrong"}
        for one, other in (({**base, "path": "a.py:1", "line": None}, base),
                           ({**base, "summary": "wrong Evidence: x"}, {**base, "evidence": "x"}),
                           ({**base, "evidence": "a\nb"}, {**base, "evidence": "a b"}),
                           ({**base, "instances": ["a.py:1, b.py:2"]}, {**base, "instances": ["a.py:1", "b.py:2"]}),
                           ({**base, "failing_input": "x"}, base)):
            with self.subTest(one=one):
                self.assertNotEqual(queue_screen._line(one), queue_screen._line(other))

    def test_a_row_shows_a_long_non_ascii_finding_whole_with_its_markup_and_newlines(self):
        """sd:9966 class pass: what Reject rebuts is shown whole, whatever it holds, newlines escaped, not folded."""
        raw = {"severity": "high", "path": "dir/ü b.py", "line": None, "summary": "wrong\n  <script>x</script> " + "é" * 5000,
               "evidence": "line one\n\tline two", "instances": [" dir/ü b.py:3 "]}
        with mock.patch.dict(os.environ, {"QUEUE_RAW": json.dumps(raw)}):
            row = self.failed()
        self.assertEqual([json.loads(line) for line in row["review_findings"]], [raw])
        self.assertIn("\\u00e9" * 5000, row["review_findings"][0])  # every character past ASCII escaped (sd:10246)
        self.assertIsNotNone(row["review"])

    def test_reject_refuses_a_review_that_already_holds_dispositions(self):
        """sd:9966 class pass: the operator adjudicated through the CLI with reasons of their own or a parked risk
        after the lane's run; the log still shows the review, and a filled template would replace each one."""
        self.failed()
        with mock.patch.dict(os.environ, {"QUEUE_RECORDED": "7"}):
            status, _, answer = self.reject()
        self.assertEqual(status, 409, answer)
        self.assertIn("lane retry", answer["error"])
        self.assertFalse(Path(f"{self.log}.dispositions").exists())
        self.assertNotIn("--dispositions-file", [word for call in self.calls() for word in call])
        self.assertNotIn("retry", [word for call in self.calls() for word in call])

    def test_reject_refuses_a_template_that_cannot_say_what_it_would_replace(self):
        """sd:9966 class pass: an sd-ship whose template names no `recorded_revision` cannot rule out a loss."""
        self.failed()
        with mock.patch.dict(os.environ, {"QUEUE_OLD_TEMPLATE": ""}):
            status, _, answer = self.reject()
        self.assertEqual(status, 400, answer)
        self.assertNotIn("--dispositions-file", [word for call in self.calls() for word in call])

    def test_a_kept_rebuttal_points_at_lane_retry_not_another_reject(self):
        """sd:9966 class pass: a second Reject now refuses the review the first one adjudicated."""
        self.failed()
        with mock.patch.dict(os.environ, {"QUEUE_RETRY_REFUSE": "cannot publish the branch"}):
            _, _, answer = self.reject()
        self.assertIn("lane retry", answer["error"])
        self.assertNotIn("pressed again", answer["error"])

    def test_a_refused_adjudication_queues_nothing(self):
        self.failed()
        self.log.write_text("")
        with mock.patch.dict(os.environ, {"QUEUE_REFUSE": "disposition proposal does not bind the current review"}):
            status, _, answer = self.reject()
        self.assertEqual(status, 400, answer)
        # sd:10246: the refusal is adjudicate's write's, not an earlier step's that ran no adjudication.
        self.assertIn("refused the rebuttal: disposition proposal does not bind", answer["error"])
        self.assertEqual(len([call for call in self.calls() if "--dispositions-file" in call]), 1)
        self.assertNotIn("retry", [word for call in self.calls() for word in call])

    def test_retry_or_approve_without_a_full_head_runs_nothing(self):
        for action, head in (("retry", None), ("approve", None), ("approve", "5" * 12), ("retry", "HEAD")):
            status, _, _ = self.move(action, item=5, head=head)
            self.assertEqual((action, head, status, self.calls()), (action, head, 400, []))
        status, _, _ = self.move("up", head="c" * 40)
        self.assertEqual((status, self.calls()), (400, []))

    def test_approve_after_a_later_run_blocked_at_another_head_is_refused_before_any_verb(self):
        # sd:3012 review: the page showed sd:5 at one head; a later run ended blocked at another, pending unchanged.
        revision = self.revision()
        self.list(self.entries() + [{"item": 5, "title": "Prepared only", "status": "prepared", "reason": "again",
                                     "expected_head": "f" * 40, "finished_at": "2026-09-06T11:00:00Z"}])
        status, _, answer = self.post("/api/queue/move", {"repo": str(self.checkout), "item": 5, "action": "approve",
                                                          "revision": revision, "head": "5" * 40})
        self.assertEqual((status, answer.get("reload")), (409, True), answer)
        self.assertEqual(self.calls(), [["-C", str(self.checkout), "lane", "list"]])

    def test_a_retry_the_lane_refuses_for_another_head_asks_the_page_to_read_again(self):
        with mock.patch.dict(os.environ, {"QUEUE_REFUSE": "sd:5's last entry is at another head", "QUEUE_CODE": "stale_head"}):
            status, _, answer = self.move("approve", item=5, head="5" * 40)
        self.assertEqual((status, answer.get("reload")), (409, True), answer)

    def test_approve_on_an_auto_repo_runs_nothing(self):
        # runner_merge=auto needs no grant; the page offers no Approve there, and a stale page is refused too.
        upsert_repo(self.connection, str(self.checkout), runner_merge="auto")
        self.connection.commit()
        status, _, _ = self.move("approve", item=5, head="5" * 40)
        self.assertEqual((status, self.calls()), (400, []))

    def test_a_refused_retry_is_the_answer(self):
        with mock.patch.dict(os.environ, {"QUEUE_REFUSE": "sd:4's last entry kept no body copy"}):
            status, _, answer = self.move("retry", item=4, head="4" * 40)
        self.assertEqual((status, answer["error"]), (400, "sd:4's last entry kept no body copy"))

    # sd:3339: only a refusal `sd-ship lane` reports wrote nothing; any other failure may come after the write landed.
    def test_a_hub_fault_an_unknown_publish_or_an_unknown_code_is_an_unknown_outcome(self):
        for code in ("hub_unavailable", "publish_unknown", "a_code_this_page_does_not_know"):
            with mock.patch.dict(os.environ, {"QUEUE_REFUSE": "The hub database did not answer.", "QUEUE_CODE": code}):
                status, _, answer = self.move("cancel", item=9)
            self.assertEqual((code, status, answer.get("outcome")), (code, 502, "unknown"), answer)
            self.assertEqual(answer["error"], "The hub database did not answer.")

    def test_a_verb_that_runs_past_its_bound_is_an_unknown_outcome(self):
        with mock.patch.object(queue_screen, "WRITE_SECONDS", 1), mock.patch.dict(os.environ, {"QUEUE_SLEEP": "10"}):
            status, _, answer = self.move("hold")
        self.assertEqual((status, answer.get("outcome")), (502, "unknown"), answer)
        self.assertNotIn("did not run", answer["error"])

    def test_an_exit_without_a_refusal_is_an_unknown_outcome(self):
        for env in ({"QUEUE_CRASH": "KeyError: 'item'"}, {"QUEUE_REFUSE": "sd:12 is running", "QUEUE_EXIT": "1"}):
            with mock.patch.dict(os.environ, env):
                status, _, answer = self.move("up")
            self.assertEqual((env, status, answer.get("outcome")), (env, 502, "unknown"), answer)

    def test_a_refusal_that_wrote_nothing_stays_a_refusal(self):
        for code in ("", "holder_alive", "head_gone", "branch_diverged", "default_branch"):
            with mock.patch.dict(os.environ, {"QUEUE_REFUSE": "refused before the write", "QUEUE_CODE": code}):
                status, _, answer = self.move("retry", item=4, head="4" * 40)
            self.assertEqual((code, status, answer), (code, 400, {"error": "refused before the write"}))

    # sd:3398: Re-queue runs `lane retry` on a cancelled entry with the head the row showed (pack sd:3389).
    def test_requeue_calls_exactly_lane_retry_with_the_item_and_its_head(self):
        status, _, answer = self.move("requeue", item=1, head="1" * 40)
        self.assertEqual((status, answer["ok"], answer["action"]), (200, True, "requeue"), answer)
        self.assertEqual(self.calls(), [["-C", str(self.checkout), "lane", "list"],
                                        ["-C", str(self.checkout), "lane", "retry", "1", "--expected-head", "1" * 40]])

    def test_requeue_without_a_full_head_runs_nothing(self):
        for head in (None, "1" * 12, "HEAD"):
            status, _, _ = self.move("requeue", item=1, head=head)
            self.assertEqual((head, status, self.calls()), (head, 400, []))

    def test_requeue_of_an_entry_that_is_not_cancelled_runs_no_verb(self):
        # The operator's ruling: the page re-queues a cancelled entry and enqueues nothing else.
        for item, head in ((4, "4" * 40), (12, "c" * 40), (77, "7" * 40)):
            self.log.write_text("")
            status, _, answer = self.move("requeue", item=item, head=head)
            self.assertEqual((item, status, self.calls()), (item, 400, [["-C", str(self.checkout), "lane", "list"]]))
            self.assertIn("cancelled", answer["error"])

    def test_requeue_after_the_item_was_cancelled_again_at_another_head_is_refused_before_any_verb(self):
        revision = self.revision()
        self.list(self.entries() + [{"item": 1, "title": "Cancelled", "status": "cancelled", "expected_head": "f" * 40,
                                     "finished_at": "2026-09-06T08:00:00Z"}])
        status, _, answer = self.post("/api/queue/move", {"repo": str(self.checkout), "item": 1, "action": "requeue",
                                                          "revision": revision, "head": "1" * 40})
        self.assertEqual((status, answer.get("reload")), (409, True), answer)
        self.assertEqual(self.calls(), [["-C", str(self.checkout), "lane", "list"]])

    def test_requeue_after_a_move_reads_the_highest_enqueue_seq_as_the_newest_entry(self):
        # sd:3419: a newer cancel listed above an older failure is the newest entry, so Re-queue takes it.
        cancelled = {"item": 9, "title": "Old failure, since retried", "status": "cancelled", "expected_head": "f" * 40,
                     "finished_at": "2026-09-06T11:00:00Z", "enqueue_seq": 99}
        self.list([cancelled] + numbered([row for row in self.entries() if row["status"] != "pending" or row["item"] != 9]))
        status, _, answer = self.move("requeue", item=9, head="f" * 40)
        self.assertEqual((status, answer.get("ok")), (200, True), answer)
        self.assertEqual(self.calls()[-1], ["-C", str(self.checkout), "lane", "retry", "9", "--expected-head", "f" * 40])

    def test_requeue_after_a_move_put_a_newer_entry_above_the_cancel_runs_no_verb(self):
        self.list([{"item": 1, "title": "Cancelled", "status": "pending", "expected_head": "1" * 40, "enqueue_seq": 99}]
                  + numbered(self.entries()))
        status, _, answer = self.move("requeue", item=1, head="1" * 40)
        self.assertEqual((status, self.calls()), (400, [["-C", str(self.checkout), "lane", "list"]]), answer)
        self.assertIn("newest entry in this lane is pending", answer["error"])

    def test_a_requeue_the_lane_refuses_answers_with_the_packs_reason(self):
        # Each refusal of pack sd:3389 writes nothing: a stale head or a newer entry asks the page to read again.
        for code, want in (("stale_head", 409), ("superseded", 409), ("head_moved", 400), ("already_merged", 400)):
            with mock.patch.dict(os.environ, {"QUEUE_REFUSE": f"refused {code}; nothing was queued", "QUEUE_CODE": code}):
                status, _, answer = self.move("requeue", item=1, head="1" * 40)
            self.assertEqual((code, status), (code, want), answer)
            if code != "stale_head":
                self.assertEqual(answer["error"], f"refused {code}; nothing was queued")

    def test_a_requeue_of_an_entry_handed_back_to_its_builder_is_refused_not_unknown(self):
        """pack sd:8601: `lane retry` refuses a handed-back entry before any write (pack sd:8584, exit 3)."""
        refusal = "sd:1's last entry was handed back to its builder (build run r9); the builder enqueues its new head"
        with mock.patch.dict(os.environ, {"QUEUE_REFUSE": refusal, "QUEUE_CODE": "handed_back"}):
            status, _, answer = self.move("requeue", item=1, head="1" * 40)
        self.assertEqual((status, answer), (400, {"error": refusal}))

    def test_a_requeue_of_an_entry_that_closes_a_member_cancelled_alone_is_refused_not_unknown(self):
        """Review round 7 of pack sd:9222: `lane retry` refuses a saved close of a member cancelled on its own
        before any write (exit 3, `member_cancelled_alone`); the page shows that refusal, not a 502 unknown."""
        refusal = "sd:3 was cancelled on its own out of the build bundle on build/sd-1, so this entry may not deliver it"
        with mock.patch.dict(os.environ, {"QUEUE_REFUSE": refusal, "QUEUE_CODE": "member_cancelled_alone"}):
            status, _, answer = self.move("requeue", item=1, head="1" * 40)
        self.assertEqual((status, answer), (400, {"error": refusal}))

    def unowned(self):
        """The pack's own refusal of a manual grant on a repository others may push to, as `sd-ship lane retry`
        prints it: the code and the text come from `refuse_unowned_manual`, so a renamed code fails here."""
        checks, lib = queue_screen.pack_module("sd_lane_owners"), queue_screen.pack_module("sd_lib")
        others = lib.RemoteAnswer(False, True, "operator-two may push to example/pack", lib.COOWNED_QUESTION,
                                  ("operator-two",))
        with mock.patch.object(checks, "default_ownership", return_value=others), \
                mock.patch.object(queue_screen.pack_module("sd_lane_train"), "default_runner_merge",
                                  return_value="manual"), \
                self.assertRaises(checks.LaneError) as caught:
            checks.refuse_unowned_manual(self.checkout)
        return {"QUEUE_CODE": caught.exception.code}, str(caught.exception).replace('"', "'")

    def test_a_manual_grant_on_a_coowned_repository_is_refused_not_unknown(self):
        """Review of sd:13125: `lane retry` refuses a manual grant, given or kept, on a repository others may push
        to before any write (exit 3, `ownership_refused`). Approve, Retry and Re-queue show that refusal; a 502
        said it was not known whether the item was queued again, when nothing was written."""
        code, refusal = self.unowned()
        self.assertEqual(code, {"QUEUE_CODE": "ownership_refused"})
        for action, item, head in (("approve", 5, "5" * 40), ("retry", 4, "4" * 40), ("requeue", 1, "1" * 40)):
            with self.subTest(action=action), mock.patch.dict(os.environ, {"QUEUE_REFUSE": refusal, **code}):
                status, _, answer = self.move(action, item=item, head=head)
                self.assertEqual((status, answer), (400, {"error": refusal}))

    def test_a_reject_whose_retry_refuses_a_coowned_repository_keeps_its_rebuttal_and_is_not_unknown(self):
        """Review of sd:13125: Reject and enqueue records its rebuttal, then `lane retry` refuses the entry's kept
        manual grant; the answer is that refusal with the rebuttal kept, not an unknown outcome."""
        code, refusal = self.unowned()
        self.failed()
        with mock.patch.dict(os.environ, {"QUEUE_RETRY_REFUSE": refusal, **code}):
            status, _, answer = self.reject()
        self.assertEqual((status, answer.get("rebutted"), answer.get("outcome")), (400, True, None), answer)
        self.assertEqual(answer["error"], f"{refusal} {queue_screen.KEPT}")

    def test_a_requeue_whose_publish_is_unknown_is_an_unknown_outcome(self):
        # `publish_unknown` also follows a push that may have landed on origin; the page cannot tell which.
        with mock.patch.dict(os.environ, {"QUEUE_REFUSE": "origin did not answer; nothing was queued",
                                          "QUEUE_CODE": "publish_unknown"}):
            status, _, answer = self.move("requeue", item=1, head="1" * 40)
        self.assertEqual((status, answer), (502, {"error": "origin did not answer; nothing was queued", "outcome": "unknown"}))

    def test_a_post_without_the_csrf_token_runs_nothing(self):
        status, _, _ = self.move(**{"X-SD-CSRF": "0" * 64})
        self.assertEqual((status, self.calls()), (403, []))

    def test_a_post_from_another_origin_runs_nothing(self):
        status, _, _ = self.move(Origin="https://example.test")
        self.assertEqual((status, self.calls()), (403, []))

    def test_a_stale_revision_is_refused_before_any_verb(self):
        revision = queue_screen.revision(json.loads(self.fixture.read_text())["entries"])
        self.list(self.entries()[::-1])  # the queue moved after the page read it
        status, _, answer = self.post("/api/queue/move", {"repo": str(self.checkout), "item": 12, "action": "up", "revision": revision})
        self.assertEqual((status, answer.get("reload")), (409, True))
        self.assertEqual(self.calls(), [["-C", str(self.checkout), "lane", "list"]])

    def test_an_unregistered_repository_or_unknown_action_runs_nothing(self):
        status, _, _ = self.post("/api/queue/move", {"repo": self.tmp.name, "item": 12, "action": "up", "revision": "x"})
        self.assertEqual((status, self.calls()), (400, []))
        status, _, _ = self.move("delete")
        self.assertEqual((status, self.calls()), (400, []))

    def reclaim(self, claim="claim-token-3:merge", revision=None):
        payload = {"repo": str(self.checkout), "item": 3, "action": "reclaim", "revision": revision or self.revision()}
        if claim is not None:
            payload["claim"] = claim
        return self.post("/api/queue/move", payload)

    def test_release_calls_lane_cancel_with_the_claim_the_row_showed(self):
        # sd:3337: `--expected-claim` binds the release to the claim the page read, in the verb's transaction
        # (pack sd:3330). The pending order is not what Release acts on, so no `--expected-revision`.
        status, _, answer = self.reclaim()
        self.assertEqual((status, answer["ok"], answer["action"]), (200, True, "reclaim"), answer)
        self.assertEqual(self.calls(), [["-C", str(self.checkout), "lane", "list"],
                                        ["-C", str(self.checkout), "lane", "cancel", "3", "--expected-claim",
                                         "claim-token-3:merge"]])

    def test_a_claim_the_lane_refuses_as_stale_asks_the_page_to_read_again(self):
        with mock.patch.dict(os.environ, {"QUEUE_REFUSE": "sd:3 is not running under claim claim-token-3:merge",
                                          "QUEUE_CODE": "stale_claim"}):
            status, _, answer = self.reclaim()
        self.assertEqual((status, answer.get("reload")), (409, True), answer)
        self.assertIn("moved on", answer["error"])

    def test_a_release_the_lane_refuses_is_the_answer(self):
        with mock.patch.dict(os.environ, {"QUEUE_REFUSE": "sd:3 is running under pid 4242 on this machine; it is not stuck",
                                          "QUEUE_CODE": "holder_alive"}):
            status, _, answer = self.reclaim()
        self.assertEqual((status, answer["error"]), (400, "sd:3 is running under pid 4242 on this machine; it is not stuck"))

    def test_a_release_the_hub_did_not_answer_is_an_unknown_outcome(self):
        # sd:3339: `lane cancel` may have released the claim before the hub fault; a 400 would say nothing changed.
        with mock.patch.dict(os.environ, {"QUEUE_REFUSE": "The hub database did not answer.", "QUEUE_CODE": "hub_unavailable"}):
            status, _, answer = self.reclaim()
        self.assertEqual((status, answer), (502, {"error": "The hub database did not answer.", "outcome": "unknown"}))

    def test_release_without_a_whole_claim_runs_nothing(self):
        for claim in (None, "", "claim-token-3", ":merge", "claim-token-3:", 7, "x" * 300 + ":merge"):
            status, _, _ = self.reclaim(claim=claim)
            self.assertEqual((claim, status, self.calls()), (claim, 400, []))
        payload = {"repo": str(self.checkout), "item": 9, "action": "cancel", "revision": self.revision(),
                   "claim": "claim-token-3:merge"}
        status, _, _ = self.post("/api/queue/move", payload)
        self.assertEqual((status, self.calls()), (400, []))

    def test_a_lane_refusal_is_the_answer(self):
        with mock.patch.dict(os.environ, {"QUEUE_REFUSE": "sd:12 is running; the queue changes only between items"}):
            status, _, answer = self.move("up")
        self.assertEqual((status, answer["error"]), (400, "sd:12 is running; the queue changes only between items"))

    def fetch(self, path):
        parts = urllib.parse.urlsplit(self.base)
        connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=10)
        self.addCleanup(connection.close)
        connection.request("GET", path, headers={"Cookie": self.cookie})
        answer = connection.getresponse()
        return answer.status, answer.getheader("Location"), answer.read().decode("utf-8")

    def test_the_old_page_is_gone_and_todays_queue_view_answers(self):
        # pack sd:7234: Queue is Today's Queue view; sd:11307 removed the old address's redirect.
        self.assertEqual(self.fetch("/queue")[:2], (404, None))
        status, _, body = self.request("/today", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        self.assertIn('id="view-queue"', body)
        self.assertNotIn("/ui/queue.js", body)
        status, _, body = self.request("/api/queue", headers={"Cookie": self.cookie})
        self.assertEqual((status, len(json.loads(body)["lanes"])), (200, 1))


def pinned_pack() -> Path:
    """The pack whose `sd_db` this process loaded: the gate's pin, or `SD_PACK_ROOT` in a hand run (sd:5140).

    Not the `sd-ship` on PATH: on the hub that is the serving copy, and a fixture database one library writes, the
    other may refuse.
    """
    return pack_bin().parent


#: Three pending entries, written by the pinned pack's own `sd_lane.store` into the fixture database.
SEED = """\
import json, sys
sys.path.insert(0, sys.argv[1])
sys.path.insert(1, sys.argv[1].rpartition("/")[0] + "/lib/sd_pack")
import sd_lane
from sd_db.database import connect, transaction
connection = connect(sys.argv[2], write=True)
with transaction(connection):
    for entry in json.loads(sys.argv[4]):
        sd_lane.store(connection, sys.argv[3], entry)
connection.close()
"""


#: The host name the pinned pack's lane writes as a holder's `host`.
HOST = """\
import sys
sys.path.insert(0, sys.argv[1])
sys.path.insert(1, sys.argv[1].rpartition("/")[0] + "/lib/sd_pack")
import sd_lane
print(sd_lane.this_host())
"""


class ThePrCheck(BrowserSession):
    """sd:8375: Read again on Queue reads each shown item's pull request on GitHub; a merged one closes its item."""

    def setUp(self):
        super().setUp()
        from sd_db import contribution_github, contributions

        self.contributions = contributions
        self.items = {}
        for n in (21, 22, 23):
            url = f"https://github.com/example/system/pull/{n}"
            self.items[n] = contributions.capture(self.connection, title=f"PR {n}", changes={"pull_url": url},
                                                  who="test")["item"]["id"]
        self.connection.commit()
        states = {21: ("merged", "9" * 40), 22: ("closed", None), 23: ("open", None)}
        self.read = []

        test = self

        class Client:
            def __init__(self, budget):
                pass

            def get(self, path):
                test.assertEqual(path, "/user")
                return {"id": 1, "login": "operator"}

        def pull(client, url, operator, **_):
            n = int(url.rsplit("/", 1)[1])
            self.read.append(n)
            if n == 23:
                raise contribution_github.Unavailable("GitHub request unavailable (exit 1)")
            return {"complete": True, "observed_at": "2026-09-06T12:00:00Z", "operator": operator, "author": operator,
                    "repo": "example/system", "title": f"PR {n}", "state": states[n][0], "head": "a" * 40,
                    "base": "b" * 40, "merge_commit": states[n][1], "draft": False, "mergeable": "unknown", "ci": "success", "ci_head": "a" * 40,
                    "ci_ids": ["check:1"], "why": ["author"], "blocking_labels": [], "labels": [], "reviews": [], "events": [],
                    "requested_reviewers": []}

        for patch in (mock.patch.object(contribution_github, "Client", Client),
                      mock.patch.object(contribution_github, "pull", pull)):
            patch.start()
            self.addCleanup(patch.stop)

    def status(self, n):
        return self.connection.execute("SELECT status FROM item WHERE id = ?", (self.items[n],)).fetchone()[0]

    def notes(self, n):
        return [row[0] for row in self.connection.execute(
            "SELECT body FROM note WHERE item = ? AND kind = 'comment' AND body LIKE 'PR http%merged%'", (self.items[n],))]

    def test_a_merged_pull_notes_its_item_and_changes_no_status(self):
        status, _, answer = self.post("/api/queue/prs/check", {"items": list(self.items.values())})
        self.assertEqual(status, 200, answer)
        self.assertEqual(answer["checked"], [self.items[21], self.items[22]])
        pull = "https://github.com/example/system/pull/"
        self.assertEqual(answer["unread"], [f"sd:{self.items[21]} open: {pull}21 merged at {'9' * 40}; close it",
                                            f"sd:{self.items[23]} left open: {pull}23: GitHub request unavailable (exit 1)"])
        self.assertEqual([self.status(n) for n in (21, 22, 23)], ["planning", "planning", "planning"])
        self.assertEqual((self.notes(21), self.notes(22)), ([f"PR {pull}21 merged at {'9' * 40}"], []))
        closed = self.contributions.snapshot(self.connection, f"github:{pull}22")
        self.assertEqual(closed["observation"]["state"], "closed")

    def test_a_check_drops_the_shared_document(self):
        """pack sd:10077: Read again posts the check, then reads /api/queue, which must build again."""
        with mock.patch.object(queue_screen, "document", return_value={"lanes": []}) as built:
            queue_screen.shared(self.connection, now=NOW)
            status, _, answer = self.post("/api/queue/prs/check", {"items": [self.items[21]]})
            self.assertEqual(status, 200, answer)
            queue_screen.shared(self.connection, now=NOW)
        self.assertEqual(built.call_count, 2)

    def test_a_second_check_adds_no_second_note(self):
        for _ in range(2):
            status, _, answer = self.post("/api/queue/prs/check", {"items": [self.items[21]]})
            self.assertEqual(status, 200, answer)
        self.assertEqual((len(self.notes(21)), self.status(21)), (1, "planning"))

    def test_only_the_named_items_are_read_and_the_request_is_bounded(self):
        status, _, _ = self.post("/api/queue/prs/check", {"items": [self.items[22]]})
        self.assertEqual((status, self.read), (200, [22]))
        for payload in ({"items": []}, {"items": ["1"]}, {"items": list(range(1, queue_screen.PR_CHECK_ITEMS + 2))},
                        {"items": [1], "extra": 1}):
            status, _, _ = self.post("/api/queue/prs/check", payload)
            self.assertEqual(status, 400, payload)


class RealLane(BrowserSession):
    """The pinned pack's `sd-ship lane` on a temporary lane root, seeded with `seeds()`.

    The pack keeps the queue in the hub database (pack sd:3282), so the entries go there through its own writer:
    a `<lane>/queue/queue.json` is only an earlier version's file, which the runner or a writing verb imports by publishing each
    pending head to `origin` (sd:10420). The checkout's origin names a GitHub repository, as every lane's must.
    """

    #: A move runs `lane list` and then the verb, each in a real `sd-ship` under the server's own bound; past both, the
    #: server itself hangs. Under load the 5 s default erred 8 tests whose server was still in bound (sd:5780).
    http_timeout = queue_screen.LIST_SECONDS + queue_screen.WRITE_SECONDS + 10

    def setUp(self):
        super().setUp()
        self.checkout = Path(self.tmp.name) / "system"
        self.checkout.mkdir()
        git(self.checkout, "init", "-q", "-b", "main")
        origin = "https://github.com/example/system.git"
        git(self.checkout, "remote", "add", "origin", origin)
        upsert_repo(self.connection, str(self.checkout), remote=origin, managed=1)
        self.connection.commit()
        # `sd-ship` opens `$HOME/.local/share/sd/sd.db`; the fixture database stands there.
        home = Path(self.tmp.name) / "home"
        (home / ".local/share/sd").mkdir(parents=True)
        (home / ".local/share/sd/sd.db").symlink_to(self.path)
        root = Path(self.tmp.name) / "lanes"
        (root / "system" / "lane" / "queue").mkdir(parents=True)
        pack = pinned_pack()
        ship = pack / "bin" / "sd-ship"
        self.assertTrue(ship.is_file(), f"no pinned sd-ship at {ship}")
        self.host = subprocess.run([sys.executable, "-c", HOST, str(pack / "bin")], check=True, capture_output=True,
                                   text=True, env={**os.environ, "HOME": str(home)}).stdout.strip()
        self.pack, self.home = pack, home
        self.store(self.seeds())
        bin_dir = Path(self.tmp.name) / "bin"
        bin_dir.mkdir()
        (bin_dir / "sd-ship").write_text(f'#!/bin/sh\nexec "{sys.executable}" "{ship}" "$@"\n')
        (bin_dir / "sd-ship").chmod(0o755)
        patch = mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}", "SD_LANE_ROOT": str(root),
                                             "HOME": str(home)})
        patch.start()
        self.addCleanup(patch.stop)

    def store(self, entries):
        """Write `entries` through the pinned pack's own `sd_lane.store`, as a runner's write would land."""
        subprocess.run([sys.executable, "-c", SEED, str(self.pack / "bin"), str(self.path), "example/system",
                        json.dumps(entries)], check=True, capture_output=True, text=True,
                       env={**os.environ, "HOME": str(self.home)})

    def seeds(self):
        return [{"id": f"seed-{n}", "item": n, "title": f"item {n}", "status": "pending", "position": n,
                 "expected_head": "e" * 40, "repository": "example/system", "branch": f"b{n}"} for n in (1, 2, 3)]

    def entries(self):
        return queue_screen.lane_list(str(self.checkout))["entries"]

    def order(self):
        return [entry["item"] for entry in self.entries() if entry["status"] == "pending"]


class ThePinnedPack(unittest.TestCase):
    """The real-lane tests write, run and read with one pack: the one whose `sd_db` this process loaded (sd:5140)."""

    def test_an_sd_ship_on_path_from_another_pack_is_not_the_pinned_pack(self):
        # On the hub, PATH's `sd-ship` is the serving copy and `SD_PACK_ROOT` the checkout. When they differ, the
        # fixture written by one pack's library and read by the other's failed 5 tests and erred 7 (SchemaTooNew).
        with tempfile.TemporaryDirectory() as other:
            ship = Path(other) / "bin" / "sd-ship"
            ship.parent.mkdir()
            ship.write_text("#!/bin/sh\nexit 1\n")
            ship.chmod(0o755)
            with mock.patch.dict(os.environ, {"PATH": f"{ship.parent}:{os.environ['PATH']}"}):
                self.assertEqual(pinned_pack(), pack_bin().parent)


class TheRealLaneBound(unittest.TestCase):
    """A real-lane request waits out the server's own `sd-ship` bounds, so load fails no test (sd:5780)."""

    def waited(self, case):
        seen = []

        class Answer:
            status, headers = 200, {}

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return b""

        def urlopen(request, timeout):
            seen.append(timeout)
            return Answer()
        session = case("run")
        session.base = "http://192.0.2.1"
        # A quiet machine, so the budget read is the case's own: `patience` scales it by the load (sd:6158).
        with mock.patch("urllib.request.urlopen", urlopen), mock.patch("os.getloadavg", return_value=(0.0, 0.0, 0.0)):
            session.request("/api/queue")
        return seen[0]

    def test_a_real_lane_request_outwaits_the_list_and_the_verb(self):
        # At load 41-54 the 5 s bound erred 8 tests, though the server's list and verb were within their own bounds.
        waited = self.waited(TheRealLane)
        self.assertGreater(waited, queue_screen.LIST_SECONDS + queue_screen.WRITE_SECONDS)
        self.assertTrue(math.isfinite(waited))
        self.assertEqual(self.waited(TheRealRelease), waited)

    def test_a_stand_in_lane_keeps_the_short_bound(self):
        # A stand-in lane runs no `sd-ship`: it keeps the base bound, not the real lane's list-and-verb one (sd:7289).
        waited = self.waited(TheMove)
        self.assertEqual(waited, BrowserSession.http_timeout)
        self.assertLess(waited, self.waited(TheRealLane))


class TheRealLane(RealLane):
    """The page's reorder is what the pinned pack's `lane list` shows."""

    def test_a_reorder_from_the_page_is_the_order_lane_list_shows(self):
        lane = queue_screen.document(self.connection, now=NOW)["lanes"][0]
        status, _, answer = self.post("/api/queue/move", {"repo": str(self.checkout), "item": 3, "action": "top",
                                                          "revision": lane["revision"]})
        self.assertEqual((status, answer.get("ok")), (200, True), answer)
        self.assertEqual(self.order(), [3, 1, 2])
        status, _, _ = self.post("/api/queue/move", {"repo": str(self.checkout), "item": 1, "action": "down",
                                                     "revision": lane["revision"]})
        self.assertEqual((status, self.order()), (409, [3, 1, 2]))

    def test_a_write_between_the_check_and_the_verb_is_refused_and_moves_nothing(self):
        # The verb checks the revision again under the queue's lock, so a writer that lands after the page's
        # check makes it refuse; the queue keeps the other writer's order.
        lane = queue_screen.document(self.connection, now=NOW)["lanes"][0]
        listed = queue_screen.lane_list

        def then_another_writer(path):
            answer = listed(path)
            queue_screen._run([queue_screen.command("sd-ship"), "-C", path, "lane", "move", "2", "top"], 30)
            return answer
        with mock.patch.object(queue_screen, "lane_list", then_another_writer):
            status, _, answer = self.post("/api/queue/move", {"repo": str(self.checkout), "item": 3, "action": "top",
                                                              "revision": lane["revision"]})
        self.assertEqual((status, answer.get("reload")), (409, True), answer)
        self.assertEqual(self.order(), [2, 1, 3])


class TheRealRelease(RealLane):
    """Release on the pinned pack's `lane cancel --expected-claim` (sd:3337): the claim the row showed is released, and
    a claim that moved on since the read is refused with nothing changed, whatever the page's revision says."""

    step = "prepare"

    def holder(self):
        return {"host": "build-2", "pid": 4242, "token": "claim-token"}

    def running(self, **change):
        return {**super().seeds()[0], "status": "running", "step": self.step, "started_at": "2026-09-06T11:50:00Z",
                "lease_until": "2026-09-06T13:00:00Z", "holder": self.holder(), "enqueued_on": "build-2", **change}

    def seeds(self):
        return [self.running(), *super().seeds()[1:]]

    def read(self):
        """What the page read: its lane and the running row with the claim Release sends."""
        lane = queue_screen.document(self.connection, now=NOW)["lanes"][0]
        merging = lane["rows"][0]
        self.assertEqual((merging["state"], merging["item"]), ("merging", 1))
        return lane, merging

    def release(self, lane, merging):
        return self.post("/api/queue/move", {"repo": str(self.checkout), "item": 1, "action": "reclaim",
                                             "revision": lane["revision"], "claim": merging["claim"]})

    def refused_unchanged(self, lane, merging):
        """The release of a claim that moved on is a 409, the lane is as the runner left it and the revision held."""
        before = self.entries()
        self.assertEqual(queue_screen.revision(before), lane["revision"])  # the page's revision cannot tell
        status, _, answer = self.release(lane, merging)
        self.assertEqual((status, answer.get("reload")), (409, True), answer)
        self.assertEqual(self.entries(), before)

    def test_release_puts_a_stuck_prepare_back_to_pending(self):
        lane, merging = self.read()
        self.assertEqual(merging["claim"], "claim-token:prepare")
        status, _, answer = self.release(lane, merging)
        self.assertEqual((status, answer.get("ok")), (200, True), answer)
        self.assertEqual([(entry["item"], entry["status"]) for entry in self.entries()],
                         [(1, "pending"), (2, "pending"), (3, "pending")])

    def test_release_fails_a_stuck_merge(self):
        self.store([self.running(step="merge")])
        lane, merging = self.read()
        status, _, answer = self.release(lane, merging)
        self.assertEqual((status, answer.get("ok")), (200, True), answer)
        # The stored row: item 1 is the fixture's done journal item, so `lane list` now leaves its failure out (sd:13889).
        stored = queue_screen.pack_module("sd_lane").stored(self.connection, "example/system")
        self.assertEqual([(entry["item"], entry["status"]) for entry in stored][0], (1, "failed"))

    def test_a_prepare_that_reached_merge_since_the_read_is_refused(self):
        # The old Release's race (sd:3284 review): a prepare read, then merge, must not be failed.
        lane, merging = self.read()
        self.store([self.running(step="merge", lease_until="2026-09-06T14:00:00Z")])
        self.refused_unchanged(lane, merging)
        self.assertEqual((self.entries()[0]["status"], self.entries()[0]["step"]), ("running", "merge"))

    def test_a_reclaim_at_the_same_revision_is_refused(self):
        # The entry was reclaimed and claimed again at the same step: the pending order never moved, a new token holds it.
        lane, merging = self.read()
        self.store([self.running(holder={"host": "build-3", "pid": 77, "token": "another-claim"})])
        self.refused_unchanged(lane, merging)
        self.assertEqual(self.entries()[0]["holder"]["token"], "another-claim")

    def test_a_finished_entry_is_refused(self):
        lane, merging = self.read()
        done = {key: value for key, value in self.running().items() if key not in ("holder", "step", "lease_until")}
        self.store([{**done, "status": "merged", "finished_at": "2026-09-06T12:05:00Z", "merge_commit": "f" * 40}])
        self.refused_unchanged(lane, merging)
        self.assertEqual(self.entries()[0]["status"], "merged")

    def test_release_of_a_holder_alive_on_this_machine_is_refused(self):
        self.store([self.running(holder={"host": self.host, "pid": os.getpid(), "token": "claim-token"})])
        lane, merging = self.read()
        before = self.entries()
        status, _, answer = self.release(lane, merging)
        self.assertEqual(status, 400, answer)
        self.assertIn("not stuck", answer["error"])
        self.assertEqual(self.entries(), before)


class TheInProcessRead(RealLane):
    """The page reads each lane in-process through the pinned pack's own `sd_lane` (sd:4955): no `lane list` runs per
    repository, and what it reads is what `lane list` prints -- the queue path, the revision and every entry."""

    def seeds(self):
        pending = super().seeds()
        return [*pending,
                {**pending[0], "id": "seed-run", "item": 4, "status": "running", "step": "merge", "position": 0,
                 "started_at": "2026-09-06T11:50:00Z", "lease_until": "2026-09-06T13:00:00Z", "body": "the body",
                 "holder": {"host": "build-2", "pid": 77, "token": "claim-token"}},
                {**pending[0], "id": "seed-merged", "item": 5, "status": "merged", "position": 5,
                 "merge_commit": "f" * 40, "finished_at": "2026-09-06T10:00:00Z"},
                {**pending[0], "id": "seed-failed", "item": 6, "status": "failed", "step": "prepare", "position": 6,
                 "reason": "gate failed", "finished_at": "2026-09-06T09:00:00Z"},
                {**pending[0], "id": "seed-again", "item": 6, "status": "cancelled", "position": -1,
                 "finished_at": "2026-09-06T09:30:00Z"}]

    def listed(self):
        """What the pinned pack's `sd-ship lane list` prints for the checkout, its exit status aside."""
        answer = queue_screen.lane_list(str(self.checkout))
        self.assertEqual(answer.pop("exit"), 0, answer)
        return answer

    def test_the_in_process_read_is_what_lane_list_prints(self):
        self.store([{**self.seeds()[0], "held": True}])
        read = queue_screen.in_process(self.connection, str(self.checkout), "https://github.com/example/system.git")
        self.assertEqual(read, self.listed())
        self.assertEqual([entry["item"] for entry in read["entries"]], [6, 4, 1, 2, 3, 5, 6])

    def test_both_reads_drop_the_failed_rows_of_a_delivered_item(self):
        """sd:13889: the page and `lane list` leave out the same rows."""
        def read():
            return queue_screen.in_process(self.connection, str(self.checkout), "https://github.com/example/system.git")

        self.assertIn("seed-failed", [entry["id"] for entry in read()["entries"]])
        self.connection.execute("INSERT OR REPLACE INTO item (id, kind, title, status, created_at, updated_at) "
                                "VALUES (6, 'task', 'Delivered', 'done', 'now', 'now')")
        self.connection.commit()
        self.assertNotIn("seed-failed", [entry["id"] for entry in read()["entries"]])
        self.assertEqual(read(), self.listed())

    def test_the_page_runs_no_lane_list(self):
        with mock.patch.object(queue_screen, "lane_list", side_effect=AssertionError("lane list ran")):
            doc = queue_screen.document(self.connection, now=NOW)
        lane = doc["lanes"][0]
        self.assertEqual(doc["problems"], [])
        self.assertEqual([(row["state"], row.get("item")) for row in lane["rows"]],
                         [("merging", 4), ("next", 1), ("next", 2), ("next", 3), ("cancelled", 6), ("landed", 5)])
        self.assertEqual(lane["revision"], queue_screen.revision(self.entries()))
        self.assertEqual(Path(lane["lane"]), Path(self.listed()["queue"]).parent.parent)

    def test_a_lane_hosted_on_a_satellite_reads_the_same_entries(self):
        # Pack sd:3003: the queue sits in the hub database whichever machine runs the lane.
        hub = queue_screen.document(self.connection, now=NOW)["lanes"][0]
        self.connection.execute("UPDATE repo SET lane_host = 'build-2' WHERE path = ?", (str(self.checkout),))
        self.connection.commit()
        with mock.patch.object(queue_screen, "lane_list", side_effect=AssertionError("lane list ran")):
            satellite = queue_screen.document(self.connection, now=NOW)["lanes"][0]
        self.assertEqual(satellite["host"], "build-2")
        self.assertEqual(satellite, {**hub, "host": "build-2"})

    def test_a_queue_file_an_earlier_version_left_is_not_read(self):
        # sd:11237, a clean break: the hub's old queue files were drained, so the page names none and reads none.
        queue = Path(os.environ["SD_LANE_ROOT"]) / "system" / "lane" / "queue" / "queue.json"
        queue.write_text(json.dumps({"entries": [{"item": 9, "status": "pending", "branch": "topic"}]}))
        with mock.patch.object(queue_screen, "lane_list", side_effect=AssertionError("lane list ran")):
            lane = queue_screen.document(self.connection, now=NOW)["lanes"][0]
        self.assertEqual(len(lane["rows"]), 6)
        self.assertNotIn("legacy", lane)

    def test_without_the_packs_bin_lane_list_answers(self):
        with mock.patch.object(queue_screen, "pack_module", side_effect=ImportError("no bin")), \
                mock.patch.object(queue_screen, "lane_list", wraps=queue_screen.lane_list) as listing:
            lane = queue_screen.document(self.connection, now=NOW)["lanes"][0]
        listing.assert_called_once_with(str(self.checkout))
        self.assertEqual(len(lane["rows"]), 6)

    def test_a_pack_without_item_rounds_answers_through_lane_list(self):
        # An earlier pack (before sd:3483) has no `item_rounds`; its own `lane list` prints what it has.
        lane_module = queue_screen.pack_module("sd_lane")
        with patch_family(lane_module, "item_rounds", None), \
                mock.patch.object(queue_screen, "lane_list", return_value={"ok": False, "error": "listed"}) as listing:
            doc = queue_screen.document(self.connection, now=NOW)
        listing.assert_called_once_with(str(self.checkout))
        self.assertEqual(doc["problems"], [{"repo": str(self.checkout), "key": str(self.checkout), "error": "listed"}])

    def test_a_failed_read_is_a_named_problem_not_an_empty_lane(self):
        lane_module = queue_screen.pack_module("sd_lane")
        with patch_family(lane_module, "stored", side_effect=sqlite3.OperationalError("database is locked")):
            doc = queue_screen.document(self.connection, now=NOW)
        self.assertEqual(doc["lanes"], [])
        self.assertEqual([problem["repo"] for problem in doc["problems"]], [str(self.checkout)])
        self.assertIn("database is locked", doc["problems"][0]["error"])


class TheShotRoute(Lane, BrowserSession):
    """sd:6728: `/lane-shots/` serves a PNG under a lane's `logs/shots-*`, and nothing else under the lane root."""

    def setUp(self):
        super().setUp()
        patch = mock.patch.dict(os.environ, {"SD_LANE_ROOT": str(self.lane.parent.parent)})
        patch.start()
        self.addCleanup(patch.stop)
        self.shot_entries()

    def fetch(self, path):
        try:
            with urllib.request.urlopen(self.base + path, timeout=10) as answer:
                return answer.status, answer.headers["Content-Type"], answer.read()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, None, b""

    def test_a_drawn_png_is_served_and_any_other_file_is_not(self):
        self.assertEqual(self.fetch("/lane-shots/system/lane/logs/shots-5-20260906T090000/home-dark-1440.png"),
                         (200, "image/png", b"\x89PNG\r\n\x1a\nshot"))
        for path in ("/lane-shots/system/lane/logs/prepare-3-20260906T115500.log",
                     "/lane-shots/system/lane/logs/shots-5-20260906T090000/home-light-375.png",
                     "/lane-shots/system/lane/logs/shots-5-20260906T090000/../../logs/x.png",
                     "/lane-shots/system/lane/gate-stale.log"):
            self.assertEqual(self.fetch(path)[0], 404, path)


def as_suggested(rows):
    """`sd_db.today.suggested`'s rows for queue rows that are all ready (pack sd:7314): the reason, due and priority."""
    return [{"id": r["id"], "repo": r["repo"], "title": r["title"], "status": r["status"], "why": "ready", "due": None,
             "priority": int(r["detail"][1:]) if r["detail"].startswith("P") else None, "since": r["since"]}
            for r in rows if r["queue"] == "ready"]


class QueueView(Lane, ReaderCase):
    """pack sd:7234: Today's Queue view against the lane document `queue_screen` builds from the fixture, the build runs
    and runner builds below, and the /api/now document with a live item and ready items."""

    BUILDS = {"error": "", "read": NOW, "show": "all", "quiet_seconds": 900, "stale_seconds": 180,
              "runs": [{"run": "r1", "attempt": 1, "repo": "/repos/alpha", "name": "alpha", "model": "opus", "step": "building",
                        "state": "stalled", "builder": True, "why": "", "outcome": None, "started": NOW, "elapsed": 1200, "beat": 20,
                        "quiet": 960, "usd": 0.42, "log": "/logs/r1.jsonl", "branch": "build/sd-7", "worktree": "/w/r1",
                        "pull": "https://github.com/example/alpha/pull/7",
                        "items": [{"item": 7, "build": 7, "status": "running", "title": "Seven"}],
                        "cancel": {"build": 7, "allowed": True, "reason": "", "revision": "a" * 64}}],
              "recent": [{"run": "r0", "build": 5, "repo": "/repos/gamma", "name": "gamma", "outcome": "interrupted",
                          "detail": "lost twice", "ended": NOW, "step": "building", "model": "opus", "usd": 1.1, "log": "",
                          "worktree": "/w/r0", "items": [{"item": 50, "build": 5, "status": "blocked", "title": "Fifty"}],
                          "retry": {"build": 5, "revision": "b" * 64, "allowed": True, "reason": "", "bundle": "blocked"}}]}
    RUNNER = {"live": [{"id": 7, "item": 7, "title": "Seven", "repo": "/repos/alpha", "role": "builder", "provider": "claude",
                        "status": "running", "lane": "serial", "queued_at": NOW, "started": NOW, "ended": None},
                       {"id": 41, "item": 41, "title": "Port the page", "repo": "~/repos/sd", "role": "merge", "provider": "claude",
                        "status": "queued", "lane": "serial", "queued_at": NOW, "started": None, "ended": None}]}
    LIVE = {"item": 40, "title": "Live work", "status": "in_progress", "repo": "~/repos/example/system", "kind": "worktree",
            "session": "worktree pack-40", "started": "2026-09-06T11:30:00Z", "elapsed": "30m", "seconds": 1800,
            "via": "branch name", "verified": True, "revision": "rev40", "item_kind": "task", "lane": ""}
    READY = [{"queue": "ready", "id": n, "repo": "~/repos/example/system", "title": f"Ready {n}", "status": "ready",
              "detail": "P1", "since": NOW} for n in (60, 61, 62, 63)] + [
             {"queue": "ready", "id": 70, "repo": "~/repos/example/beta", "title": "Beta ready", "status": "ready",
              "detail": "-", "since": NOW}]

    JS = """
// A repo row by its key or its shown name (sd:9258: the key is the repo row's path; the name is for display).
const keyOf = k => ([...String(ELS.queue.html || '').matchAll(/class="pick" data-open="([^"]*)">([^<]*)</g)].find(m => m[2] === k) || [0, k])[1];
const open = k => ELS.queue.listeners.click[0]({ target: { closest: s => s === 'tr.repo' ? { dataset: { repo: keyOf(k) } } : null } });
// A change on one of the bar's selects (shell.list.pick); OUT.focus is the select the redraw gives the keyboard back to.
const choose = (key, value) => ELS['queue-filters'].listeners.change[0]({ target: { type: 'select-one', dataset: { pick: key }, value },
  currentTarget: { querySelectorAll: () => [...ELS['queue-filters'].html.matchAll(/<select [^>]*data-pick="(\\w+)"/g)].map(m => ({ dataset: { pick: m[1] }, focus() { OUT.focus = m[1]; } })) } });
const pickView = v => choose('qview', v);
const press = v => ELS['queue-filters'].listeners.click[0]({ target: { closest: s => s === 'button[data-f="qshow"]' ? { dataset: { v } } : null } });
const act = (sel, data) => ELS.queue.listeners.click[0]({ target: { closest: s => s === sel ? { disabled: false, dataset: data } : null } });
const repos = () => [...ELS.queue.html.matchAll(/<tr class="repo" data-repo="[^"]*" aria-expanded="(true|false)">[\\s\\S]*?class="pick" data-open="[^"]*">([^<]*)</g)].map(m => m[2] + ':' + m[1]);
const keys = () => [...ELS.queue.html.matchAll(/<tr class="repo" data-repo="([^"]*)"/g)].map(m => m[1]);
const kids = () => [...ELS.queue.html.matchAll(/<tr class="child" data-type="([a-z]+)"/g)].map(m => m[1]);
OUT.urls = []; window.shell.url = q => OUT.urls.push(q);
"""

    def setUp(self):
        super().setUp()
        self.doc["active"] = {"rows": [self.LIVE], "sources": {}, "error": ""}
        self.doc["queues"] = {"rows": self.READY, "suggested": as_suggested(self.READY), "error": ""}

    # pack sd:7314: with no `show` key Suggested is on; the view's tests start from every filter off, as `?show=` keeps it.
    SYSTEM = "~/repos/example/system"

    def run_view(self, body, search="?show=", answers=None, before="", first=""):
        """`before` runs after today.js and before the page starts; `first` runs before today.js is read."""
        answers = {"/api/queue": [200, queue_screen.document(self.connection, now=NOW)],
                   "/api/queue/builds?show=all": [200, self.BUILDS], "/api/queue/runner": [200, self.RUNNER],
                   "/api/queue/move": [200, {"ok": True, "edits": "Edits take effect at the next item boundary."}],
                   # sd:9258: a tasks read with no task; one not read leaves the parked box unknown, not 0.
                   "/api/tasks": [200, {"rows": [], "ideas": []}],
                   **(answers or {})}
        # sd:9258: the fixtures' SYSTEM is the system checkout's repo key, the path the lane fixture registers.
        answers = json.loads(json.dumps(answers).replace(self.SYSTEM, str(self.checkout)))
        self.doc = json.loads(json.dumps(self.doc).replace(self.SYSTEM, str(self.checkout)))
        after = (f"\nconst QDOCS = {json.dumps(answers)};\n"
                 "ANSWER = (p, b) => p === '/api/now' ? [200, DOC0] : QDOCS[p] || [404, { error: 'no answer' }];\n" + before)
        start = ("document.dispatchEvent(new CustomEvent('shell:view', { detail: { id: 'queue', first: true } }));\n"
                 "await flush(); await flush(); await flush();\n")
        return self.run_page(self.JS + start + body, search=search, after=after, before=first)


class TheView(QueueView):
    """The Queue view as a table: one row per repo, its rows under it."""

    def pr_answers(self, check=(200, {"checked": [901], "unread": ["sd:902 left open: not read"]})):
        doc = queue_screen.document(self.connection, now=NOW)
        row = {"title": "PR", "repo": "system", "url": "https://github.com/example/system/pull/1", "lane": "awaiting_them",
               "on": "reviewers", "since": NOW, "waited": 60, "approximate": False, "draft": False, "stale": False}
        doc["prs"] = {"rows": [{**row, "item": 901}, {**row, "item": 902}, {**row, "item": 901}, {**row, "item": None}],
                      "error": ""}
        return {"/api/queue": [200, doc], "/api/queue/prs/check": list(check)}

    # sd:8375: the post is counted against the reads so far: the page reads Queue again after it, not before.
    AT = "const A0 = ANSWER; ANSWER = (p, b) => { if (p === '/api/queue/prs/check') OUT.at = OUT.gets.length; return A0(p, b); };\n"

    def test_read_again_on_queue_checks_the_shown_prs_once_then_reads_again(self):
        out = self.run_view("window.shell.view.current = () => 'queue'; R.before = OUT.gets.length;"
                            " await window.PAGE_AGAIN.run(); await flush(); await flush(); R.note = ELS['queue-note'].textContent;",
                            answers=self.pr_answers(), before=self.AT)
        self.assertEqual([p[:2] for p in out["posts"]], [["/api/queue/prs/check", {"items": [901, 902]}]])
        self.assertEqual(out["at"], out["R"]["before"], "the page read again before the check answered")
        self.assertIn("/api/queue", out["gets"][out["at"]:])
        self.assertIn("sd:902 left open: not read", out["R"]["note"])

    def test_read_again_on_queue_with_no_pr_row_checks_nothing_and_reads(self):
        answers = self.pr_answers()
        answers["/api/queue"][1]["prs"] = {"rows": [], "error": ""}
        out = self.run_view("window.shell.view.current = () => 'queue'; await window.PAGE_AGAIN.run(); await flush();",
                            answers=answers)
        self.assertEqual(out["posts"], [])
        self.assertEqual(out["gets"].count("/api/queue"), 2)

    def test_read_again_off_queue_or_a_failed_check_still_reads(self):
        out = self.run_view("await window.PAGE_AGAIN.run(); await flush();", answers=self.pr_answers())
        self.assertEqual(out["posts"], [])
        out = self.run_view("window.shell.view.current = () => 'queue'; await window.PAGE_AGAIN.run(); await flush(); await flush();"
                            " R.note = ELS['queue-note'].textContent;",
                            answers=self.pr_answers((502, {"error": "gh failed"})))
        self.assertIn("Pull requests not checked on GitHub: gh failed", out["R"]["note"])
        self.assertEqual(out["gets"].count("/api/queue"), 2)

    HOT = {"item": 7, "mark": "off", "revision": "c" * 64, "bundle": [7, 8]}
    HOT_CHANGE = ("const hot = v => { const m = ELS.queue.html.match(/<select id=\"hot-run-r1\"[^>]*data-hot-item=\"(\\d+)\" "
                  "data-hot-rev=\"([a-f0-9]*)\" data-hot-bundle=\"([^\"]*)\"/);"
                  " const sel = { disabled: false, value: v, dataset: { hotItem: m[1], hotRev: m[2], hotBundle: m[3].replace(/&quot;/g, '\"'),"
                  " hotfix: (ELS.queue.html.match(/<select id=\"hot-run-r1\"[^>]*data-hotfix=\"([a-z]+)\"/) || [])[1] } };"
                  " ELS.queue.listeners.change.forEach(f => f({ target: { closest: s => s === 'select[data-hot-item]' ? sel : null } })); };\n")

    def hot_view(self, mark, body):
        builds = json.loads(json.dumps(self.BUILDS))
        builds["runs"][0]["hotfix"] = {**self.HOT, "mark": mark}
        answers = {"/api/queue/builds?show=all": [200, builds],
                   "/api/items/7": [200, {"item": {"id": 7}, "notes": [], "revision": "d" * 64}]}
        return self.run_view(self.HOT_CHANGE + "open('alpha'); R.html = ELS.queue.html;" + body, answers=answers)

    def test_a_bundle_rows_hotfix_sets_hot_on_its_lead_and_super_is_off_with_its_reason(self):
        """A bundle's build row carries the Hotfix control of its lead item: Hot posts the lead's edit with the
        revision the row read and the bundle's items for its note; Super is off and says why."""
        out = self.hot_view("off", " hot('super'); await flush(); R.superPosts = OUT.posts.length;"
                                   " hot('hot'); await flush(); await flush(); R.note = ELS['queue-note'].textContent;")
        [select] = re.findall(r'<select id="hot-run-r1"[^>]*>.*?</select>', out["R"]["html"], re.S)
        self.assertIn('aria-label="Hotfix of bundle lead #7"', select)
        self.assertIn('<option value="off" selected>Off</option><option value="hot">Hot</option>', select)
        self.assertRegex(select, r'<option value="super" disabled title="set by sd-ship hotfix pin --item N[^"]*">Super \(sd-ship hotfix pin\)</option>')
        self.assertEqual(out["R"]["superPosts"], 0, "Super wrote nothing")
        self.assertEqual([p[:2] for p in out["posts"]],
                         [["/api/items/7", {"hotfix": "hot", "revision": "c" * 64, "bundle": [7, 8]}]])

    def test_a_bundle_rows_hotfix_off_clears_the_mark(self):
        """Off on a row whose lead is hot clears the mark through the same edit route."""
        out = self.hot_view("hot", " hot('off'); await flush(); await flush();")
        self.assertIn('<option value="hot" selected>Hot</option>', out["R"]["html"])
        self.assertEqual([p[:2] for p in out["posts"]],
                         [["/api/items/7", {"hotfix": "off", "revision": "c" * 64, "bundle": [7, 8]}]])

    def test_a_lane_rows_hotfix_sets_hot_on_its_entry_item_and_off_clears(self):
        """sd:12719: a waiting lane entry, a bundle's lead, carries the Hotfix control: Hot posts the entry item's
        edit with the bundle its merge closes, Super is off and says why, and Off clears the mark."""
        doc = queue_screen.document(self.connection, now=NOW)
        [row] = [r for lane in doc["lanes"] for r in lane["rows"] if (r.get("item"), r["state"]) == (9, "next")]
        row["hotfix"] = {"item": 9, "mark": "off", "revision": "e" * 64, "bundle": [9, 4]}
        change = self.HOT_CHANGE.replace("hot-run-r1", "hot-entry-9-next")
        answers = {"/api/queue": [200, doc], "/api/items/9": [200, {"item": {"id": 9}, "notes": [], "revision": "f" * 64}]}
        out = self.run_view(change + "open('system'); R.html = ELS.queue.html; hot('super'); await flush();"
                            " R.superPosts = OUT.posts.length; hot('hot'); await flush(); await flush();", answers=answers)
        [select] = re.findall(r'<select id="hot-entry-9-next"[^>]*>.*?</select>', out["R"]["html"], re.S)
        self.assertIn('aria-label="Hotfix of bundle lead #9"', select)
        self.assertRegex(select, r'<option value="super" disabled title="set by sd-ship hotfix pin --item N[^"]*">Super \(sd-ship hotfix pin\)</option>')
        self.assertEqual(out["R"]["superPosts"], 0, "Super wrote nothing")
        self.assertEqual([p[:2] for p in out["posts"]],
                         [["/api/items/9", {"hotfix": "hot", "revision": "e" * 64, "bundle": [9, 4]}]])
        row["hotfix"]["mark"] = "hot"
        out = self.run_view(change + "open('system'); hot('off'); await flush(); await flush();", answers=answers)
        self.assertEqual([p[:2] for p in out["posts"]],
                         [["/api/items/9", {"hotfix": "off", "revision": "e" * 64, "bundle": [9, 4]}]])

    def test_each_repo_is_one_closed_row_that_a_click_opens_and_a_second_click_closes(self):
        out = self.run_view("R.closed = [repos(), kids()]; open('system'); R.open = [repos(), kids()];"
                            " open('system'); R.again = [repos(), kids()];")
        self.assertEqual(out["R"]["closed"], [["system:false", "alpha:false", "sd:false"], []])
        self.assertEqual(out["R"]["open"][0], ["system:true", "alpha:false", "sd:false"])
        self.assertEqual(out["R"]["open"][1], ["working"] * 3 + ["merging", "next", "next", "blocked", "blocked"])
        self.assertEqual(out["R"]["again"], [["system:false", "alpha:false", "sd:false"], []])
        # The view's first show reads Running now with the table (sd:15983): the page's own read may be hours old.
        self.assertEqual(out["gets"], ["/api/now", "/api/queue", "/api/queue/builds?show=all", "/api/queue/runner", "/api/tasks", "/api/now"])

    def test_repos_order_by_merging_then_the_other_counts_then_name(self):
        # pack sd:7679 (operator 2026-11-05): the busiest repo first, compared count by count, nearest to landing first (merging,
        # review, next, building, working, blocked, suggested), each most first; a tie goes by repo name. A row's state does not order it.
        def asg(n, repo):
            return {**self.RUNNER["live"][0], "id": n, "item": n, "repo": repo}
        runner = {"live": self.RUNNER["live"] + [asg(n, "/repos/many") for n in (81, 82, 83, 84)]
                  + [asg(n, "/repos/aaa") for n in (91, 92)]}
        out = self.run_view("R.repos = repos();", answers={"/api/queue/runner": [200, runner]})
        # system merges one and works three; alpha builds one (a stalled build), which that order puts before
        # working; many works four, aaa two, sd one.
        self.assertEqual(out["R"]["repos"], ["system:false", "alpha:false", "many:false", "aaa:false", "sd:false"])

    def test_the_repos_keep_their_order_when_the_boxes_read_as_work_moves(self):
        """sd:15969: the boxes put working before review; the repo sort keeps review, nearer to landing, before working."""
        lanes = queue_screen.document(self.connection, now=NOW)
        lanes["prs"] = {"error": "", "rows": [
            {"item": 90, "title": "Waits", "repo": "~/repos/example/solo", "url": "https://github.com/example/solo/pull/90",
             "lane": "awaiting_them", "on": "reviewers", "since": "2026-09-06T11:00:00+00:00", "waited": 3600}]}
        runner = {"live": [{**self.RUNNER["live"][0], "id": n, "item": n, "repo": "/repos/many"} for n in (81, 82, 83, 84)]}
        out = self.run_view("R.repos = repos();", answers={"/api/queue": [200, lanes], "/api/queue/runner": [200, runner]})
        order = [repo.split(":")[0] for repo in out["R"]["repos"]]
        self.assertLess(order.index("solo"), order.index("many"), order)

    def test_opening_a_repo_closes_the_one_that_was_open(self):
        out = self.run_view("open('system'); open('alpha'); R.repos = repos(); R.kids = kids(); R.html = ELS.queue.html;")
        self.assertEqual(out["R"]["repos"], ["system:false", "alpha:true", "sd:false"])
        self.assertEqual(out["R"]["kids"], ["working"])
        self.assertIn('data-run="r1"', out["R"]["html"])
        self.assertNotIn("Live work", out["R"]["html"])

    def test_each_row_carries_its_type_in_words_beside_its_state_glyph(self):
        out = self.run_view("open('system'); R.html = ELS.queue.html.split('<tr class=\"repo\" data-repo=\"' + keyOf('system') + '\"')[1]"
                            ".split('<tr class=\"repo\"')[0];", search="?show=suggested,ended")
        found = re.findall(r'(?:<tr class="(repo|child)"[^>]*|^ aria-expanded="true")>\s*<td class="mk"><span class="g-(\w+)" aria-hidden="true">(.)</span>'
                           r'<span class="sr">([a-z ]+) · </span>(\w+)</td>', out["R"]["html"])
        system = [f[1:] for f in found]
        self.assertEqual(system[0], ("warning", "■", "needs you", "repo"))
        self.assertEqual([f[3] for f in system[1:]], ["working"] * 3 + ["merging", "next", "next", "blocked", "blocked"]
                         + ["suggested"] * 4 + ["ended", "ended"])
        self.assertIn(("caution", "▲", "look", "next"), system, "a held next row is ▲")
        self.assertEqual([f[3] for f in system if f[3] == "blocked"], ["blocked", "blocked"])
        self.assertTrue(all(f[0] == "warning" and f[1] == "■" for f in system if f[3] == "blocked"))
        # Every row has its type in words: no row is told by its colour alone.
        self.assertEqual(len(re.findall(r'<tr class="child"', out["R"]["html"])) + 1, len(found))

    def test_a_tripped_row_offers_release_names_the_hold_and_moves_nothing(self):
        """Lane review of pack sd:13602: a tripped entry is a held next row whose Release makes it pending once;
        `lane move` refuses it, so its up, down and top buttons are off, and its line names the breaker's hold."""
        reason = "held by the lane circuit breaker at round 6 (from round 6): split the item"
        self.list(self.entries() + [{"item": 21, "title": "Tripped", "status": "tripped", "expected_head": "d" * 40,
                                     "breaker": {"round": 6, "held": reason}}])
        out = self.run_view("open('system'); R.html = ELS.queue.html;", search="?show=suggested,ended")
        group = out["R"]["html"].split('aria-label="Order of sd:21"')[1].split("</div>")[0]
        buttons = dict(re.findall(r'data-act="(\w+)"[^>]*?( disabled)?>', group))
        self.assertEqual({act: bool(off) for act, off in buttons.items()},
                         {"up": True, "down": True, "top": True, "release": False, "cancel": False})
        line = out["R"]["html"].split('aria-label="Order of sd:21"')[0].rsplit("<tr", 1)[1]
        self.assertIn(reason, line)
        self.assertNotIn("skipped until released", line)
        self.assertIn("tripped, no place", line)

    def next_line(self, item):
        out = self.run_view("open('system'); R.html = ELS.queue.html;", search="?show=suggested,ended")
        return out["R"]["html"].split(f'aria-label="Order of sd:{item}"')[0].rsplit("<tr", 1)[1]

    def test_a_next_row_shows_its_early_review_verdict(self):
        """sd:13979. sd:13935 records the lane's early review of a waiting entry's landing and the read
        carries it; the row's line showed the gate alone."""
        self.list([{**entry, "speculation": {"status": "success", "summary": "sd-check pass", "review": {
            "status": "blocking", "blockers": 2, "head": "b" * 40}}} if entry["status"] == "pending" and entry["item"] == 9
            else entry for entry in self.entries()])
        self.assertIn("gate <b>success</b> (sd-check pass) · early review <b>blocking</b> (2 blockers) · head", self.next_line(9))
        # An entry no early review read says nothing of one: no verdict is no "clean".
        self.assertNotIn("early review", self.next_line(12))

    def test_an_early_review_that_gave_no_verdict_says_why_as_text(self):
        reason = "the review <b>fell</b> short of its policy"
        self.list([{**entry, "speculation": {"status": "success", "summary": "sd-check pass", "review": {
            "status": "skipped", "reason": reason}}} if entry["status"] == "pending" and entry["item"] == 9
            else entry for entry in self.entries()])
        line = self.next_line(9)
        self.assertIn("early review <b>skipped</b> (the review &lt;b&gt;fell&lt;/b&gt; short of its policy)", line)

    def test_a_tripped_row_leaves_the_last_pending_rows_down_off(self):
        """Lead review advisory of pack sd:13602: the tripped row counted as a next row, so the last pending
        row's Down stayed on and did nothing."""
        reason = "held by the lane circuit breaker at round 6 (from round 6): split the item"
        self.list(self.entries() + [{"item": 21, "title": "Tripped", "status": "tripped", "expected_head": "d" * 40,
                                     "breaker": {"round": 6, "held": reason}}])
        out = self.run_view("open('system'); R.html = ELS.queue.html;", search="?show=suggested,ended")
        group = out["R"]["html"].split('aria-label="Order of sd:12"')[1].split("</div>")[0]
        self.assertRegex(group, r'data-act="down"[^>]*? disabled>')

    @staticmethod
    def repo_detail(html, key):
        """The detail cell of repo `key`'s parent row: its extra classes, its other attributes and its contents."""
        # `key` is the row's key or its shown name (sd:9258).
        found = re.search(rf'(?:<tr class="repo" data-repo="{key}"|class="pick" data-open="[^"]*">{key}</button>)'
                          r'.*?<td class="detail([^"]*)"([^>]*)>(.*?)</td>', html, re.S)
        return found.group(1, 2, 3)

    # sd:12570: each box's title is its count, then the Detail head's line for it (FLOW).
    BOX = {"parked": "· Parked: set aside by hand or by the nightly prune.",
           "suggested": "· Suggested: ready, due or planned, with no build yet.",
           "working": "· Working: a build queued for a builder slot, a live session or a lane gate.",
           "building": "· Building: a builder is writing the code now.",
           "next": "· Next: built and lead-reviewed, queued in the lane, waiting its turn.",
           "review": "· Review: the lane&#39;s merge review and gate run on the pull request. 0 on you, 0 on reviewers.",
           "merging": "· Merging: the lane runner claimed it and is merging it into main.",
           "blocked": "· Blocked: a failed build or review, or a wait on another item.",
           "advisory": "· Advisory: a review advisory filed for a later fix."}

    def test_each_box_says_its_count_and_what_it_counts_on_hover(self):
        # Pack sd:7383: the native title names the count and the meaning; the aria-label stays.
        self.doc["advisories"]["show"] = True
        out = self.run_view("open('system'); R.html = ELS.queue.html;", search="?show=suggested,parked")
        titles = re.findall(r'<span class="pip[^"]*" title="([^"]*)">', self.repo_detail(out["R"]["html"], "system")[2])
        want = [f"{n} {self.BOX[k]}" for n, k in zip((0, 4, 3, 0, 2, 1, 1, 1, 0), self.BOX, strict=True)]
        # sd:12787: item 5, prepared, waits on the operator's review.
        want[5] = "1 · Review: the lane&#39;s merge review and gate run on the pull request. 1 on you, 0 on reviewers."
        self.assertEqual(titles, want)

    def test_each_repo_row_counts_working_merging_next_blocked_review_and_suggested_in_six_boxes(self):
        # sd:15969 (operator 2026-12-26): suggested is the leftmost box, and merging the last step before blocked.
        # pack sd:7272: the lane ledger's three boxes (#1768 removed them) stand in the parent row's detail cell, in place
        # of the text tally. Pack sd:7314 adds working first and suggested last (operator 07:10 local time: a repo with five
        # working rows read 0 0 0). Each counts every row of the repo, so a filter hides no count. A box is lit only when
        # its count is not zero; blocked is the warning lamp; the label says all five in words. Suggested is off in the
        # first read and on in the second: its count is 4 in both, all of system's ready items (sd:7869).
        # Pack sd:8083 adds review after blocked: the PR waits, none here.
        # sd:12211: the suggested, advisory and parked boxes count while their filters are on.
        self.doc["advisories"]["show"] = True
        out = self.run_view("press('ended'); press('suggested'); press('parked'); R.closed = ELS.queue.html; open('system');"
                            " R.open = ELS.queue.html; R.tally = ELS['queue-tally'].html;")
        # Pack sd:7383: each box also carries its count and meaning in its title.
        # sd:12787: item 5, prepared, waits on the operator's review: review, not blocked.
        system = ' aria-label="4 suggested, 3 working, 0 building, 2 next, 1 review, 1 merging, 1 blocked, 0 advisory, 0 parked"', \
            (f'<span class="pip" title="0 {self.BOX["parked"]}">0</span>'
             f'<span class="pip on" title="4 {self.BOX["suggested"]}">4</span><span class="pip on" title="3 {self.BOX["working"]}">3</span>'
             f'<span class="pip" title="0 {self.BOX["building"]}">0</span><span class="pip on" title="2 {self.BOX["next"]}">2</span>'
             '<span class="pip caution" title="1 · Review: the lane&#39;s merge review and gate run on the pull request. 1 on you, 0 on reviewers.">1</span>'
             f'<span class="pip on" title="1 {self.BOX["merging"]}">1</span><span class="pip warn" title="1 {self.BOX["blocked"]}">1</span>'
             f'<span class="pip" title="0 {self.BOX["advisory"]}">0</span>')
        alpha = ' aria-label="0 suggested, 0 working, 1 building, 0 next, 0 review, 0 merging, 0 blocked, 0 advisory, 0 parked"', "".join(
            f'<span class="pip{" on" if k == "building" else ""}" title="{int(k == "building")} {self.BOX[k]}">{int(k == "building")}</span>' for k in self.BOX)
        for html in (out["R"]["closed"], out["R"]["open"]):
            # pack sd:8138: each box sits in its toggle button; the boxes themselves are unchanged.
            for key, want in (("system", system), ("alpha", alpha)):
                extra, attrs, body = self.repo_detail(html, key)
                self.assertEqual((extra, attrs, re.sub(r"</?button[^>]*>", "", body)), (" pipe", *want))
        self.assertEqual(re.sub(r"<[^>]*>", "", self.repo_detail(out["R"]["closed"], "system")[2]), "043021110", "the text tally is gone")
        self.assertRegex(out["R"]["tally"], r"<span>\d+ working</span>", "the page's tally stays")

    def test_the_boxes_recount_on_the_30_s_read_and_on_a_read_after_a_build_starts(self):
        # pack sd:7314: a repo with five working rows read 0 0 0. Its working box counts each read's rows: the 30 s
        # timer's, and Today's read again after a write such as Build (reading.reread draws, and the draw reads the queue).
        builds = json.loads(json.dumps(self.BUILDS))

        def more(n):
            return {**builds["runs"][0], "run": f"r{n}", "items": [{"item": n, "build": n, "status": "running", "title": "More"}],
                    "cancel": {**builds["runs"][0]["cancel"], "build": n}}
        out = self.run_view(
            "const label = () => (ELS.queue.html.match(/data-repo=\"\\/repos\\/alpha\"[\\s\\S]*?class=\"detail pipe\" aria-label=\"([^\"]*)\"/) || [])[1];"
            " R.first = label(); window.shell.view.current = () => 'queue';"
            f" QDOCS['/api/queue/builds?show=all'] = [200, {json.dumps({**builds, 'runs': [*builds['runs'], more(70)]})}];"
            " TICKS[0](); await flush(); await flush(); await flush(); R.tick = label();"
            f" QDOCS['/api/queue/builds?show=all'] = [200, {json.dumps({**builds, 'runs': [*builds['runs'], more(70), more(71)]})}];"
            " refresh(); await flush(); await flush(); await flush(); await flush(); R.reread = label();",
            before="var TICKS = []; setInterval = f => TICKS.push(f);\n")
        self.assertEqual((out["R"]["first"], out["R"]["tick"], out["R"]["reread"]),
                         tuple(f"suggested off, 0 working, {n} building, 0 next, 0 review, 0 merging, 0 blocked, advisory off, parked off" for n in (1, 2, 3)))

    def test_a_lane_that_was_not_read_counts_nothing_and_says_so(self):
        # A failed read is not zero (sd:7272): a repo whose lane was not read says so in place of its boxes.
        lanes = queue_screen.document(self.connection, now=NOW)
        lanes["problems"] = [{"repo": "/repos/alpha", "key": "/repos/alpha", "error": "no checkout on this machine"}]
        read = self.run_view("R.html = ELS.queue.html;", answers={"/api/queue": [200, lanes]})["R"]["html"]
        self.assertIn('<span class="pip warn" title="1 · Blocked', self.repo_detail(read, "system")[2])
        self.assertEqual(self.repo_detail(read, "alpha")[1:], ("", '<span class="g-unknown" aria-hidden="true">▨</span> lane not read'))
        unread = self.run_view("R.html = ELS.queue.html;", answers={"/api/queue": [502, {"error": "down"}]})["R"]["html"]
        for key in ("system", "alpha"):
            self.assertNotIn("pip", self.repo_detail(unread, key)[2], key)
            self.assertIn("lane not read", self.repo_detail(unread, key)[2], key)

    # pack sd:11958: the system lane runs on a satellite, alpha's on the hub; sd has no lane, so no host.
    HOST = "const pickHost = v => choose('qhost', v);\n"

    def hosts(self, bar):
        """The Machine select's options and the picked one: ([values], picked); no select is None."""
        select = re.search(r'<label class="label" for="f-qhost">Machine</label><select id="f-qhost" class="fsel" data-pick="qhost">(.*?)</select>', bar)
        return select and (re.findall(r'<option value="([^"]*)"', select[1]), re.search(r'value="([^"]*)" selected', select[1])[1])

    def host_answers(self, satellite="build-2", extra=()):
        doc = queue_screen.document(self.connection, now=NOW)
        system = doc["lanes"][0]
        doc["lanes"] = [{**system, "host": satellite},
                        *({**system, "repo": key.split("/")[-1], "path": key, "key": key, "host": host, "rows": []}
                          for key, host in (("/repos/alpha", "hub"), *extra))]
        return {"/api/queue": [200, doc]}

    def test_the_host_filter_shows_one_lane_hosts_repos_and_keeps_it_in_the_url(self):
        """pack sd:11958 (operator 2026-12-02): one control beside the Show filters keeps only the repos whose lane
        runs on one host; a repo with no lane (sd) has no known host and shows under every host (review)."""
        out = self.run_view(self.HOST + "R.filters = ELS['queue-filters'].html; R.all = repos();"
                            " R.tallyAll = ELS['queue-tally'].html; pickHost('build-2'); OUT.kept = OUT.focus; R.sat = repos();"
                            " R.tally = ELS['queue-tally'].html; R.pressed = ELS['queue-filters'].html; press('ended');"
                            " pickHost(''); R.back = repos();", answers=self.host_answers())
        self.assertEqual(self.hosts(out["R"]["filters"]), (["", "hub", "build-2"], ""))
        self.assertIn('<option value="" selected>All</option>', out["R"]["filters"])
        self.assertEqual(out["R"]["all"], ["system:false", "alpha:false", "sd:false"])
        self.assertEqual(out["R"]["sat"], ["system:false", "sd:false"])
        self.assertEqual(self.hosts(out["R"]["pressed"])[1], "build-2")
        self.assertEqual(out["kept"], "qhost", "the redraw replaced the select, so the pick lost the keyboard")
        self.assertNotEqual(out["R"]["tally"], out["R"]["tallyAll"], "the tally follows the host filter")
        self.assertIn("1 merging", out["R"]["tally"])
        # All again: every repo, gamma's ended build too now that Ended builds is on.
        self.assertEqual(out["R"]["back"], ["system:false", "alpha:false", "sd:false", "gamma:false"])
        # Each write keeps both keys: a Show press keeps the host, and All drops the key.
        self.assertEqual(out["urls"], [{"show": "", "host": "build-2"}, {"show": "ended", "host": "build-2"},
                                       {"show": "ended"}])

    def test_auto_pickup_closes_the_filter_row_at_its_right_end(self):
        """Operator 2026-12-26: "move the auto pickup button to the right". The filter row reads Show, then Machine, then
        View, then the Auto-pickup button, a .btn straight in the row, which shell.css sends to its right end."""
        answers = {**self.host_answers(), "/api/queue/builds?show=all": [200, {**self.BUILDS, "pickup": {
            "on": True, "value": "on", "error": ""}}]}
        bar = self.run_view("R.filters = ELS['queue-filters'].html;", answers=answers)["R"]["filters"]
        self.assertLess(bar.index('data-f="qshow"'), bar.index('data-pick="qhost"'))
        self.assertLess(bar.index('data-pick="qhost"'), bar.index('data-pick="qview"'))
        self.assertRegex(bar, r'>Stages</option></select></div><button class="btn quiet sm" type="button" data-pickup="off" aria-pressed="true"[^>]*>'
                              r'Auto-pickup: on</button>$')
        css = {name: (v2.HERE / "static" / name).read_text(encoding="utf-8") for name in ("shell.css", "today.css")}
        self.assertIn(":is(.toolbar-2, .filters, .filters > .fbar) > .btn:not(.btn ~ .btn) { margin-left: auto; }", css["shell.css"])
        self.assertNotIn("#queue-filters", css["today.css"], "the row keeps no rule of its own")

    def test_a_host_in_the_url_is_restored_and_an_unknown_one_shows_all(self):
        out = self.run_view("R.repos = repos(); R.filters = ELS['queue-filters'].html;", search="?show=&host=hub",
                            answers=self.host_answers())
        self.assertEqual(out["R"]["repos"], ["alpha:false", "sd:false"])
        self.assertEqual(self.hosts(out["R"]["filters"])[1], "hub")
        gone = self.run_view("R.repos = repos(); R.filters = ELS['queue-filters'].html;", search="?show=&host=retired",
                             answers=self.host_answers())
        self.assertEqual(gone["R"]["repos"], ["system:false", "alpha:false", "sd:false"])
        self.assertEqual(self.hosts(gone["R"]["filters"])[1], "")

    def test_open_in_queue_on_a_repo_another_host_runs_shows_all_hosts_and_opens_it(self):
        """pack sd:11958 review: with the hub chosen, Open in Queue on the system lane (build-2) set the open repo,
        the filter dropped it and nothing opened; the explicit open sets the filter back to All, URL too."""
        system = json.dumps(str(self.checkout))
        out = self.run_view(self.HOST + "const c = REG.find(x => x.id === 'today.lane.queue');"
                            f" R.said = c.run({{ repoKey: {system}, repoPath: {system} }});"
                            " R.repos = repos(); R.filters = ELS['queue-filters'].html;"
                            " c.run({ repoKey: '/repos/alpha', repoPath: '/repos/alpha' }); R.after = repos();",
                            search="?show=&host=hub", answers=self.host_answers())
        self.assertEqual(out["R"]["said"], "Queue opens")
        self.assertEqual(out["R"]["repos"], ["system:true", "alpha:false", "sd:false"])
        self.assertEqual(self.hosts(out["R"]["filters"])[1], "")
        self.assertEqual(out["urls"], [{"show": ""}], "the filter's reset is written to the URL once")
        # A repo the filter keeps opens with the filter left alone: All stays All, and no second write.
        self.assertEqual(out["R"]["after"], ["system:false", "alpha:true", "sd:false"])

    def test_open_in_queue_on_a_repo_the_host_keeps_leaves_the_filter(self):
        out = self.run_view("const c = REG.find(x => x.id === 'today.lane.queue');"
                            " c.run({ repoKey: '/repos/alpha', repoPath: '/repos/alpha' }); R.repos = repos();"
                            " R.filters = ELS['queue-filters'].html;", search="?show=&host=hub",
                            answers=self.host_answers())
        self.assertEqual(out["R"]["repos"], ["alpha:true", "sd:false"])
        self.assertEqual(self.hosts(out["R"]["filters"])[1], "hub")
        self.assertEqual(out["urls"], [])

    def test_one_lane_host_draws_no_host_control(self):
        out = self.run_view("R.filters = ELS['queue-filters'].html; R.repos = repos();", search="?show=&host=hub")
        self.assertIsNone(self.hosts(out["R"]["filters"]))
        self.assertIn('data-pick="qview"', out["R"]["filters"])
        self.assertEqual(out["R"]["repos"], ["system:false", "alpha:false", "sd:false"])

    def test_a_host_with_no_row_says_so_by_name(self):
        # sd's runner build has no lane, so it would show under every host; this host has no row without it.
        runner = {"live": [a for a in self.RUNNER["live"] if a["repo"] != "~/repos/sd"]}
        out = self.run_view("R.html = ELS.queue.html;", search="?show=&host=build-3",
                            answers={**self.host_answers(extra=(("/repos/quiet", "build-3"),)),
                                     "/api/queue/runner": [200, runner]})
        self.assertIn("No lane on build-3 is working, merging, next or blocked.", out["R"]["html"])

    def test_a_repo_whose_lane_was_not_read_shows_under_every_host(self):
        """pack sd:11958 review: an unread lane is a problem, not a lane, so its host is not known. Its running
        build shows under every host filter, with its lane-not-read marker: an unknown host hides no work."""
        answers = self.host_answers(extra=(("/repos/quiet", "hub"),))
        doc = answers["/api/queue"][1]
        doc["lanes"] = [lane for lane in doc["lanes"] if lane["key"] != "/repos/alpha"]
        doc["problems"] = [{"repo": "/repos/alpha", "key": "/repos/alpha", "error": "no checkout on this machine"}]
        for host in ("hub", "build-2"):
            with self.subTest(host=host):
                out = self.run_view("R.repos = repos(); R.html = ELS.queue.html;", search=f"?show=&host={host}",
                                    answers=answers)
                self.assertIn("alpha:false", out["R"]["repos"])
                self.assertEqual(self.repo_detail(out["R"]["html"], "alpha")[1:],
                                 ("", '<span class="g-unknown" aria-hidden="true">▨</span> lane not read'))

    def test_suggested_adds_each_repos_ready_items_and_a_repo_that_has_only_those(self):
        out = self.run_view("R.before = repos(); press('suggested'); open('system'); R.after = repos(); R.kids = kids();"
                            " R.html = ELS.queue.html; R.filters = ELS['queue-filters'].html;")
        self.assertNotIn("beta:false", out["R"]["before"])
        self.assertIn("beta:false", out["R"]["after"])
        self.assertEqual(out["R"]["kids"].count("suggested"), 4, "all four (sd:10760: no cap)")
        self.assertIn("#60 Ready 60", out["R"]["html"])
        self.assertIn("#63 Ready 63", out["R"]["html"])
        self.assertEqual(out["urls"], [{"show": "suggested"}])
        self.assertIn('data-f="qshow" data-v="suggested" aria-pressed="true"', out["R"]["filters"])
        kept = self.run_view("R.repos = repos();", search="?show=suggested")
        self.assertIn("beta:false", kept["R"]["repos"])

    def test_advisory_items_are_hidden_until_the_advisories_toggle_is_on(self):
        # sd:10915: #61 is an advisory item; off (the row unset) its suggested row is gone, on it shows.
        self.doc["advisories"] = {"key": "dashboard.queue_advisories", "ids": [61], "row": None, "show": False, "error": ""}
        out = self.run_view("open('system'); R.html = ELS.queue.html; R.filters = ELS['queue-filters'].html;",
                            search="?show=suggested")
        self.assertNotIn("#61 Ready 61", out["R"]["html"])
        self.assertIn("#60 Ready 60", out["R"]["html"])
        self.assertIn('data-f="qshow" data-v="advisory" aria-pressed="false"', out["R"]["filters"])
        self.doc["advisories"].update(row="on", show=True)
        out = self.run_view("open('system'); R.html = ELS.queue.html;", search="?show=suggested")
        self.assertIn("#61 Ready 61", out["R"]["html"])

    def test_advisories_sit_after_ended_builds_as_a_filter_and_after_blocked_as_a_box(self):
        """sd:11198 (operator 2026-11-30): the Advisories filter is drawn as Suggested is, and each repo row has an Adv
        box, right after Blk (sd:15969), counting its open advisory items, hidden or shown."""
        from sd_dashboard import tasks_screen
        made = [self.item(f"Advisory {n}", kind="task", priority=4, repo=str(self.checkout)) for n in (1, 2)]
        for one in made:
            self.connection.execute("UPDATE item SET source = 'task-ref', external_id = ? WHERE id = ?",
                                    (f"advisory:sd:{one}", one))
        self.doc["advisories"] = {"key": "dashboard.queue_advisories", "ids": made, "row": "on", "show": True,
                                  "error": ""}
        answers = {"/api/tasks": [200, tasks_screen.document(self.connection, now=NOW)]}
        out = self.run_view("R.html = ELS.queue.html; R.filters = ELS['queue-filters'].html;", answers=answers,
                            search="?show=suggested")
        order = re.findall(r'data-f="qshow" data-v="(\w+)"', out["R"]["filters"])
        # sd:15969 (operator 2026-12-26): Suggested, then Ended builds, as work moves; then the lists that are no step:
        # Advisories, External last (sd:13784). Parked follows All items (operator 2026-12-26), though its box leads the row's.
        self.assertEqual(order, ["open", "parked", "suggested", "ended", "advisory", "external"])
        seg = {v: b for b, v in re.findall(r'(<button type="button" data-f="qshow" data-v="(\w+)"[^>]*>)',
                                           out["R"]["filters"])}
        self.assertEqual(seg["advisory"].replace("advisory", "suggested"), seg["suggested"])
        self.assertIn('Advisories <span class="n">2</span></button>', out["R"]["filters"])
        _, attrs, body = self.repo_detail(out["R"]["html"], "system")
        boxes = re.findall(r'data-tile="(\w+)"', body)
        # sd:15969: Suggested leads the boxes; the Adv box comes right after Blocked, the first that is no step.
        self.assertEqual((boxes[0], boxes[boxes.index("blocked") + 1]), ("suggested", "advisory"), boxes)
        self.assertIn('title="2 · Advisory: a review advisory filed for a later fix.">2</span>', body)
        self.assertIn("1 blocked, 2 advisory, ", attrs)
        self.assertIn('"4 suggested, ', attrs)
        head = (v2.HERE / "today.html").read_text(encoding="utf-8")
        self.assertRegex(head, r'>blk<span class="sr">[^<]*</span></abbr><abbr title="[^"]*">adv<')

    def test_the_adv_box_opens_exactly_the_rows_it_counts(self):
        """sd:11198 review: the box counted /api/tasks' advisory tasks and opened only rows another filter had
        drawn, so it promised 2 and opened none. Each open advisory task is one advisory row, as a parked task is,
        hidden or shown, unless another box holds it (sd:12787); an idea kind, a done one or one with no repo is none."""
        from sd_dashboard import tasks_screen
        made = [self.item(f"Advisory {n}", kind="task", priority=4, repo=str(self.checkout)) for n in (1, 2)]
        made.append(self.item("Advisory idea", kind="idea", priority=4, repo=str(self.checkout)))
        made.append(self.item("Advisory nowhere", kind="task", priority=4))
        for one in made:
            self.connection.execute("UPDATE item SET source = 'task-ref', external_id = ? WHERE id = ?",
                                    (f"advisory:sd:{one}", one))
        answers = {"/api/tasks": [200, tasks_screen.document(self.connection, now=NOW)]}
        for show in (False, True):
            with self.subTest(show=show):
                self.doc["advisories"] = {"key": "dashboard.queue_advisories", "ids": made, "row": "on" if show else None,
                                          "show": show, "error": ""}
                out = self.run_view(self.TILE + " R.closed = ELS.queue.html; open('system'); R.kids = kids();"
                                    " tile('system', 'advisory'); R.tiled = kids(); R.html = ELS.queue.html;", answers=answers)
                _, attrs, body = self.repo_detail(out["R"]["closed"], "system")
                if not show:
                    # sd:12211: with Advisories off the box counts nothing and no advisory row shows.
                    self.assertIn(", advisory off, ", attrs)
                    self.assertNotIn("advisory", out["R"]["kids"])
                    continue
                self.assertIn("2 advisory, ", attrs)
                self.assertIn('title="2 · Advisory: a review advisory filed for a later fix.">2</span>', body)
                self.assertEqual(out["R"]["kids"].count("advisory"), 2, "sd:12211: Advisories on shows its rows")
                self.assertEqual(out["R"]["tiled"], ["advisory", "advisory"])
                self.assertIn("Advisory 1", out["R"]["html"])
                self.assertIn("Advisory 2", out["R"]["html"])
                self.assertNotIn("Advisory idea", out["R"]["html"])
                self.assertRegex(out["R"]["html"], r'>2 advisory \(\d+ rows\) · Show all</button>')

    def test_a_repo_whose_only_rows_are_advisories_is_listed_so_its_adv_box_can_be_pressed(self):
        """sd:11198 review round 4: the repo filter kept a parked-only repo and dropped an advisory-only one, so
        its Adv box could not be pressed. It is listed as a parked-only repo is, its rows under the pressed box."""
        from sd_dashboard import tasks_screen
        solo = self.repo("/repos/solo-advisory")
        made = self.item("Lone advisory", kind="task", priority=4, repo=solo)
        self.connection.execute("UPDATE item SET source = 'task-ref', external_id = ? WHERE id = ?",
                                (f"advisory:sd:{made}", made))
        self.doc["advisories"] = {"key": "dashboard.queue_advisories", "ids": [made], "row": "on", "show": True,
                                  "error": ""}
        answers = {"/api/tasks": [200, tasks_screen.document(self.connection, now=NOW)]}
        out = self.run_view(self.TILE + " R.keys = keys(); R.closed = ELS.queue.html; open('/repos/solo-advisory');"
                            " R.open = kids(); tile('/repos/solo-advisory', 'advisory'); R.tiled = kids();"
                            " R.html = ELS.queue.html;", answers=answers)
        self.assertIn("/repos/solo-advisory", out["R"]["keys"])
        self.assertIn("1 advisory, ", self.repo_detail(out["R"]["closed"], "/repos/solo-advisory")[1])
        self.assertEqual(out["R"]["open"], ["advisory"], "sd:12211: Advisories on shows the row")
        self.assertEqual(out["R"]["tiled"], ["advisory"])
        self.assertIn("Lone advisory", out["R"]["html"])

    # Lane review of sd:11198, class: the Adv box's presence or count taken from a read other than /api/tasks,
    # the one read its rows come from. Each instance: a lane read that failed, per repo or whole; a tasks read
    # that failed.
    def advisory_answers(self):
        from sd_dashboard import tasks_screen
        made = self.item("Lane-free advisory", kind="task", priority=4, repo=str(self.checkout))
        self.connection.execute("UPDATE item SET source = 'task-ref', external_id = ? WHERE id = ?",
                                (f"advisory:sd:{made}", made))
        self.doc["advisories"] = {"key": "dashboard.queue_advisories", "ids": [made], "row": "on", "show": True,
                                  "error": ""}
        return {"/api/tasks": [200, tasks_screen.document(self.connection, now=NOW)]}

    def test_a_repo_whose_lane_was_not_read_still_offers_its_adv_box(self):
        answers = self.advisory_answers()
        problem = queue_screen.document(self.connection, now=NOW)
        problem["problems"] = [{"repo": str(self.checkout), "key": str(self.checkout), "error": "no checkout"}]
        for why, lanes in (("per-repo lane unread", [200, problem]), ("global lane unread", [502, {"error": "down"}])):
            with self.subTest(why):
                out = self.run_view(self.TILE + " R.html = ELS.queue.html; tile('system', 'advisory'); R.kids = kids();"
                                    " R.tiled = ELS.queue.html;", answers={**answers, "/api/queue": lanes})
                cell = self.repo_detail(out["R"]["html"], "system")[2]
                self.assertIn("lane not read", cell)
                self.assertIn('title="1 · Advisory: a review advisory filed for a later fix.">1</span>', cell)
                self.assertEqual(out["R"]["kids"], ["advisory"])
                self.assertIn("Lane-free advisory", out["R"]["tiled"])

    def test_all_items_and_advisories_on_draw_an_open_advisory_once(self):
        """Lead review of sd:12211 at bd33a3913: with All items and Advisories both on, an open advisory task
        with no lane or build row was drawn as an open row and as an advisory row, the same id twice."""
        answers = self.advisory_answers()
        self.connection.execute("UPDATE item SET status = 'in_progress' WHERE title = 'Lane-free advisory'")
        from sd_dashboard import tasks_screen
        answers["/api/tasks"] = [200, tasks_screen.document(self.connection, now=NOW)]
        out = self.run_view("open('system'); R.html = ELS.queue.html;", search="?show=open,advisory", answers=answers)
        self.assertEqual(out["R"]["html"].count("Lane-free advisory"), 1, out["R"]["html"])
        # The All items count leaves it out too: the open advisory is no All items row (lead review, round 2).
        out = self.run_view("R.filters = ELS['queue-filters'].html;", search="?show=open,advisory", answers=answers)
        self.assertRegex(out["R"]["filters"], r'data-v="open"[^>]*>[^<]*<span class="n">0</span>')

    def test_a_failed_tasks_read_leaves_the_adv_box_unknown_not_zero(self):
        self.doc["advisories"]["show"] = True
        out = self.run_view("R.html = ELS.queue.html;", answers={"/api/tasks": [502, {"error": "down"}]})
        _, attrs, body = self.repo_detail(out["R"]["html"], "system")
        self.assertIn(", advisory not read, ", attrs)
        self.assertNotIn('title="0 · Advisory', body)
        self.assertRegex(body, r'data-tile="advisory"[^>]* disabled><span class="pip" title="advisory: tasks not read: down">▨</span>')

    def test_a_failed_tasks_read_says_not_read_beside_a_lane_not_read(self):
        """sd:11370: with the lane and the tasks read both failed, the cell drew no Adv or Parked box, as if
        there were none; each says it was not read, as it does beside a lane that was read."""
        problem = queue_screen.document(self.connection, now=NOW)
        problem["problems"] = [{"repo": str(self.checkout), "key": str(self.checkout), "error": "no checkout"}]
        for why, lanes in (("per-repo lane unread", [200, problem]), ("global lane unread", [502, {"error": "x"}])):
            with self.subTest(why):
                self.doc["advisories"]["show"] = True
                out = self.run_view("R.html = ELS.queue.html;", search="?show=parked",
                                    answers={"/api/tasks": [502, {"error": "down"}], "/api/queue": lanes})
                cell = self.repo_detail(out["R"]["html"], "system")[2]
                self.assertIn("lane not read", cell)
                self.assertIn('title="advisory: tasks not read: down">▨</span>', cell)
                self.assertIn('title="parked: tasks not read: down">▨</span>', cell)

    def test_the_advisories_toggle_posts_its_row_and_reads_today_again(self):
        self.doc["advisories"] = {"key": "dashboard.queue_advisories", "ids": [61], "row": None, "show": False, "error": ""}
        answers = {"/api/settings/row": [200, {"key": "dashboard.queue_advisories", "value": "on", "was": None}]}
        out = self.run_view("R.before = OUT.gets.length; press('advisory'); await flush(); await flush(); await flush();"
                            " R.after = OUT.gets.slice(R.before); R.said = ELS['queue-said'].textContent;", answers=answers)
        self.assertEqual([p[:2] for p in out["posts"]],
                         [["/api/settings/row", {"key": "dashboard.queue_advisories", "value": "on", "before": None}]])
        self.assertIn("/api/now", out["R"]["after"])
        # sd:15448 (operator 2026-12-22): the pressed button says it; no status line.
        self.assertEqual(out["R"]["said"], "")
        self.assertEqual(out["urls"], [], "the toggle is the setting row, not a ?show= key")

    #: sd:15448: the first settings post meets a 409 (another read moved the row); Today's reads after it answer FRESH.
    STALE = ("let rowPosts = 0; const A1 = ANSWER;\n"
             "ANSWER = (p, b) => p === '/api/settings/row' ? (++rowPosts === 1"
             " ? [409, { error: 'dashboard.queue_advisories changed since it was read; read it again', reload: true }]"
             " : NEXT) : p === '/api/now' && rowPosts ? [200, FRESH] : A1(p, b);\n")
    PRESS = ("press('advisory'); for (let i = 0; i < 8; i++) await flush();"
             " R.said = ELS['queue-said'].textContent; R.hidden = ELS['queue-said'].hidden;"
             " R.filters = ELS['queue-filters'].html;")

    def stale_view(self, fresh_row, then=(200, {"key": "dashboard.queue_advisories", "value": "on", "was": None})):
        self.doc["advisories"] = {"key": "dashboard.queue_advisories", "ids": [61], "row": None, "show": False, "error": ""}
        fresh = json.loads(json.dumps(self.doc))
        fresh["advisories"].update(row=fresh_row, show=fresh_row == "on")
        before = f"const FRESH = {json.dumps(fresh)}, NEXT = {json.dumps(list(then))};\n" + self.STALE
        return self.run_view(self.PRESS, before=before)

    def test_an_advisories_toggle_that_meets_one_stale_answer_retries_with_the_row_read_again(self):
        """sd:15448: a 409 reads Today again and posts once more with the row that read saw; no status line."""
        out = self.stale_view(None)
        self.assertEqual([p[:2] for p in out["posts"]],
                         [["/api/settings/row", {"key": "dashboard.queue_advisories", "value": "on", "before": None}]] * 2)
        self.assertEqual(out["R"]["said"], "")
        self.assertTrue(out["R"]["hidden"])

    def test_a_stale_answer_whose_row_already_holds_the_press_posts_nothing_more(self):
        """sd:15448: the row read again already shows advisories, so the retry has nothing to write."""
        out = self.stale_view("on")
        self.assertEqual(len(out["posts"]), 1)
        self.assertEqual(out["R"]["said"], "")
        self.assertIn('data-v="advisory" aria-pressed="true"', out["R"]["filters"])

    def test_an_error_left_after_the_retry_is_said(self):
        """sd:15448: a line shows only when a non-stale error remains."""
        out = self.stale_view(None, then=(500, {"error": "database is locked"}))
        self.assertEqual(len(out["posts"]), 2)
        self.assertEqual(out["R"]["said"], "Advisory items not shown: database is locked")

    def test_a_press_while_today_is_read_again_posts_nothing(self):
        """sd:15448, why a lone operator met the 409: busy ended before the reread landed, so a second press while
        /api/now was out posted the row the first press had already changed as `before`."""
        self.doc["advisories"] = {"key": "dashboard.queue_advisories", "ids": [61], "row": None, "show": False, "error": ""}
        answers = {"/api/settings/row": [200, {"key": "dashboard.queue_advisories", "value": "on", "was": None}]}
        hold = ("let posted = false, release = null; const A1 = ANSWER;\n"
                "ANSWER = (p, b) => { if (p === '/api/settings/row') posted = true;"
                " return p === '/api/now' && posted ? new Promise(ok => { release = () => ok([200, DOC0]); }) : A1(p, b); };\n")
        out = self.run_view("press('advisory'); for (let i = 0; i < 6; i++) await flush();"
                            " R.held = !!release; press('advisory'); for (let i = 0; i < 6; i++) await flush();"
                            " release(); for (let i = 0; i < 6; i++) await flush();",
                            answers=answers, before=hold)
        self.assertTrue(out["R"]["held"], "the reread after the post was not held")
        self.assertEqual(len(out["posts"]), 1, "a press while the reread was out posted the stale row")

    def test_an_advisories_read_that_failed_hides_nothing_and_says_so(self):
        self.doc["advisories"] = {"key": "dashboard.queue_advisories", "ids": [], "row": None, "show": True,
                                  "error": "database is locked"}
        out = self.run_view("open('system'); R.html = ELS.queue.html; R.filters = ELS['queue-filters'].html;"
                            " R.note = ELS['queue-note'].textContent;", search="?show=suggested")
        self.assertIn("#61 Ready 61", out["R"]["html"])
        self.assertNotIn('data-v="advisory"', out["R"]["filters"])
        self.assertIn("Advisory items not read: database is locked", out["R"]["note"])

    def test_suggested_is_on_with_no_show_key_and_turned_off_stays_off_on_a_reload(self):
        # pack sd:7314 (operator request): no `show` key starts Suggested on. Turning every filter off writes `show=` empty,
        # so a reload keeps them off; a key naming other filters keeps Suggested off, as before.
        out = self.run_view("R.filters = ELS['queue-filters'].html; R.before = repos(); press('suggested'); R.after = repos();",
                            search="")
        self.assertIn('data-f="qshow" data-v="suggested" aria-pressed="true"', out["R"]["filters"])
        self.assertIn("beta:false", out["R"]["before"])
        self.assertNotIn("beta:false", out["R"]["after"])
        self.assertEqual(out["urls"], [{"show": ""}])
        for search in ("?show=", "?show=ended"):
            with self.subTest(search=search):
                kept = self.run_view("R.filters = ELS['queue-filters'].html; R.repos = repos();", search=search)
                self.assertIn('data-f="qshow" data-v="suggested" aria-pressed="false"', kept["R"]["filters"])
                self.assertNotIn("beta:false", kept["R"]["repos"])

    def test_a_repo_with_ten_suggested_items_draws_all_ten(self):
        # sd:10760 (operator 2026-11-25): Suggested draws every item per repo, in sd-next's order; it cut at nine (sd:8008).
        self.doc["queues"]["suggested"] = [{"id": n, "repo": "~/repos/example/system", "title": f"Next {n}", "status": "ready",
                                            "why": "ready", "due": None, "priority": None} for n in range(61, 71)]
        out = self.run_view("open('system'); R.html = ELS.queue.html;", search="?show=suggested")
        drawn = re.findall(r'<tr class="child" data-type="suggested" data-item="(\d+)"', out["R"]["html"])
        self.assertEqual(drawn, [str(n) for n in range(61, 71)])

    def test_a_suggested_item_due_today_or_overdue_says_due_and_its_status(self):
        # pack sd:8238: an open item due today or before is suggested as `due`; its detail names the date, not ready.
        self.doc["queues"]["suggested"] = [{"id": 90, "repo": "~/repos/example/system", "title": "Overdue",
                                            "status": "planning", "why": "due", "due": "2026-09-01", "priority": 2}]
        out = self.run_view("open('system'); R.html = ELS.queue.html;", search="?show=suggested")
        found = re.findall(r'<tr class="child" data-type="suggested" data-item="(\d+)".*?<td class="detail">(.*?)</td>',
                           out["R"]["html"], re.S)
        self.assertEqual(found, [("90", "due 2026-09-01 · P2 · planning")])

    def test_suggested_is_sd_nexts_order_less_live_items_each_with_why(self):
        # pack sd:7314: Suggested is what sd-next offers next, ranked server-side (sd_db.today.suggested): ready, then
        # planned, then unscheduled. The view drops a live item and keeps the rest (sd:10760). Each detail says why;
        # a row that is not ready shows its status. A planning row offers Build, which sets it ready first (sd:15858).
        def row(n, why, status, priority=None, due=None):
            return {"id": n, "repo": "~/repos/example/system", "title": f"Next {n}", "status": status, "why": why,
                    "due": due, "priority": priority}
        self.doc["queues"]["suggested"] = [row(60, "ready", "ready", 1), row(40, "planned", "in_progress", due="2026-09-08"),
                                           row(80, "planned", "planning", 2, "2026-09-20"), row(81, "unscheduled", "planning", 0),
                                           row(82, "unscheduled", "ready")]
        out = self.run_view("open('system'); R.html = ELS.queue.html; R.build = cmd('item.build').when({ id: '80' });",
                            search="?show=suggested")
        found = re.findall(r'<tr class="child" data-type="suggested" data-item="(\d+)".*?<td class="detail">(.*?)</td>',
                           out["R"]["html"], re.S)
        self.assertEqual(found, [("60", "ready · P1"), ("80", "planned for 2026-09-20 · P2 · planning"),
                                 ("81", "unscheduled P0 · planning"), ("82", "unscheduled · ready")])
        self.assertIn('aria-label="4 suggested, 3 working, 0 building, 2 next, 1 review, 1 merging, 1 blocked, advisory off, parked off"', out["R"]["html"])
        self.assertIs(out["R"]["build"], True)

    def test_suggested_leaves_out_an_item_with_no_repo_so_no_unassociated_group_shows(self):
        # pack sd:7731 (operator ruling on sd:7699): a ready item with no repo is no Suggested row; it stays on Tasks.
        def row(n, repo):
            return {"id": n, "repo": repo, "title": f"Next {n}", "status": "ready", "why": "ready", "due": None, "priority": 2}
        self.doc["queues"]["suggested"] = [row(60, "~/repos/example/system"), row(4501, None), row(4503, None), row(4504, "")]
        out = self.run_view("R.repos = repos(); open('system'); R.html = ELS.queue.html; R.filters = ELS['queue-filters'].html;",
                            search="")
        self.assertEqual([r for r in out["R"]["repos"] if r.startswith(":")], [], "no Unassociated group")
        self.assertNotIn("Unassociated", out["R"]["html"])
        self.assertIn('data-type="suggested" data-item="60"', out["R"]["html"])
        self.assertIn('Suggested <span class="n">1</span>', out["R"]["filters"])

    def test_ended_builds_adds_ended_rows_and_a_repo_that_has_only_those(self):
        out = self.run_view("R.before = repos(); press('ended'); R.after = repos(); open('gamma'); R.gamma = ELS.queue.html;"
                            " open('system'); R.kids = kids(); press('suggested');")
        self.assertNotIn("gamma:false", out["R"]["before"])
        self.assertIn("gamma:false", out["R"]["after"])
        self.assertIn('data-build="retry" data-run="r0"', out["R"]["gamma"])
        self.assertIn('data-copy="sd builds get 5"', out["R"]["gamma"])
        self.assertEqual(out["R"]["kids"][-2:], ["ended", "ended"])
        self.assertEqual(out["urls"], [{"show": "ended"}, {"show": "suggested,ended"}])
        kept = self.run_view("R.repos = repos();", search="?show=ended")
        self.assertIn("gamma:false", kept["R"]["repos"])

    def test_a_teammate_run_is_a_working_row_with_its_worktree_due_time_and_beat(self):
        """pack sd:7221: a lead's in-session builder shows beside the build runs, by repo, with its bundle's items."""
        team = {**self.BUILDS["runs"][0], "run": "t1", "teammate": True, "state": "working", "model": "", "log": "",
                "pull": "", "worktree": "/w/alpha-8", "branch": "feat/sd-8", "due": "2026-09-06T13:00:00Z", "beat": 300,
                "items": [{"item": 8, "build": 8, "status": "in_session", "title": "Eight"},
                          {"item": 9, "build": 9, "status": "in_session", "title": "Nine"}],
                "cancel": {"build": 8, "allowed": False, "reason": "its lead ends it: sd builds beat 8 --end",
                           "revision": ""}}
        builds = {**self.BUILDS, "runs": [*self.BUILDS["runs"], team]}
        out = self.run_view("open('alpha'); R.alpha = ELS.queue.html;",
                            answers={"/api/queue/builds?show=all": [200, builds]})
        row = out["R"]["alpha"].split('<tr class="child" data-type="working" data-run="t1"')[1].split("</tr>")[0]
        for text in ("#8 Eight", "#9 Nine", "<b>working</b> · teammate · worktree <code>/w/alpha-8</code>",
                     "branch feat/sd-8", "beat 5m 0s ago", 'title="its lead ends it: sd builds beat 8 --end"'):
            self.assertIn(text, row)
        self.assertRegex(row, r"due \d\d:\d\d")

    def test_a_builder_session_in_its_runs_worktree_is_the_runs_row_alone(self):
        """sd:11165: a running build and its builder's session in the same worktree drew two working rows."""
        builder = {**self.LIVE, "item": 7, "title": "Seven", "repo": "/repos/alpha", "session": "Worktree r1",
                   "run": "r1"}
        self.doc["active"] = {"rows": [builder], "sources": {}, "error": ""}
        out = self.run_view("open('alpha'); R.alpha = ELS.queue.html;")
        rows = re.findall(r'<tr class="child" data-type="[a-z]+"[^>]*>', out["R"]["alpha"])
        self.assertEqual(1, len(rows), rows)
        self.assertIn('data-run="r1"', rows[0])
        # A run not read draws the session's own row, so the item still shows.
        unread = self.run_view("open('alpha'); R.alpha = ELS.queue.html;",
                               answers={"/api/queue/builds?show=all": [200, {**self.BUILDS, "error": "locked"}]})
        self.assertIn('data-id="live:7"', unread["R"]["alpha"])

    def test_a_session_for_another_item_in_a_runs_worktree_keeps_its_row(self):
        """sd:11165 lane round 1: a lead's `--item 8` process in run r1's worktree is item 8's work, not r1's
        builder: both rows show, the run's and the session's."""
        other = {**self.LIVE, "item": 8, "title": "Eight", "repo": "/repos/alpha", "kind": "process",
                 "session": "sd-ship adjudicate", "via": "--item 8", "run": "r1"}
        self.doc["active"] = {"rows": [other], "sources": {}, "error": ""}
        out = self.run_view("open('alpha'); R.alpha = ELS.queue.html;")
        self.assertIn('data-run="r1"', out["R"]["alpha"])
        self.assertIn('data-id="live:8"', out["R"]["alpha"])

    def test_a_builder_session_under_a_run_drawn_as_its_pr_row_keeps_its_row(self):
        """sd:11165 review: a run in the lane whose PR is a PR row draws no row of its own (sd:9114), so a session of
        a bundle member with no PR row of its own is that member's only row: the run hides it only when drawn."""
        url = "https://github.com/example/alpha/pull/7"
        run = {**self.BUILDS["runs"][0], "step": "enqueued", "state": "merging", "why": "waits on review", "pull": url,
               "items": [{"item": 7, "build": 7, "status": "running", "title": "Seven"},
                         {"item": 8, "build": 8, "status": "running", "title": "Eight"}]}
        doc = queue_screen.document(self.connection, now=NOW)
        doc["prs"] = {"error": "", "rows": [
            {"item": 7, "title": "Seven", "repo": "/repos/alpha", "url": url, "lane": "awaiting_them",
             "on": "reviewers", "since": NOW, "waited": 60}]}
        member = {**self.LIVE, "item": 8, "title": "Eight", "repo": "/repos/alpha", "session": "Worktree r1",
                  "run": "r1"}
        self.doc["active"] = {"rows": [member], "sources": {}, "error": ""}
        out = self.run_view("open('alpha'); R.alpha = ELS.queue.html;", answers={
            "/api/queue": [200, doc], "/api/queue/builds?show=all": [200, {**self.BUILDS, "runs": [run]}]})
        self.assertNotIn('data-run="r1"', out["R"]["alpha"])
        self.assertIn('data-pr="7"', out["R"]["alpha"])
        self.assertIn('data-id="live:8"', out["R"]["alpha"])

    def test_a_run_whose_cancel_was_asked_says_so_in_its_row(self):
        """pack sd:9375: a cancelled run read `running` until its supervisor's beat, so the operator asked again."""
        run = {**self.BUILDS["runs"][0], "cancel_requested": "cancelled by operator",
               "cancel": {**self.BUILDS["runs"][0]["cancel"], "allowed": False, "reason": "asked"}}
        out = self.run_view("open('alpha'); R.alpha = ELS.queue.html;",
                            answers={"/api/queue/builds?show=all": [200, {**self.BUILDS, "runs": [run]}]})
        self.assertIn("· cancel requested: cancelled by operator", out["R"]["alpha"])
        plain = self.run_view("open('alpha'); R.alpha = ELS.queue.html;")
        self.assertNotIn("cancel requested", plain["R"]["alpha"])

    def test_a_satellite_run_names_its_host_and_log_path_and_copies_no_tail(self):
        """Pack sd:7933: a satellite's run logs on that host; a hub's `tail -f` of its path would follow nothing."""
        run = {**self.BUILDS["runs"][0], "host": "work", "quiet": None, "state": "working"}
        out = self.run_view("open('alpha'); R.alpha = ELS.queue.html;",
                            answers={"/api/queue/builds?show=all": [200, {**self.BUILDS, "runs": [run]}]})
        self.assertIn("· on work · log <code>/logs/r1.jsonl</code>", out["R"]["alpha"])
        self.assertNotIn("tail -f", out["R"]["alpha"])

    def test_a_run_in_the_lane_reads_merging_not_working(self):
        """sd:8960: a build run at `enqueued` waits on review, so its row says merging."""
        run = {**self.BUILDS["runs"][0], "step": "enqueued", "state": "merging", "why": "waits on review"}
        out = self.run_view("open('alpha'); R.alpha = ELS.queue.html;",
                            answers={"/api/queue/builds?show=all": [200, {**self.BUILDS, "runs": [run]}]})
        self.assertIn("<b>merging</b> · build r1", out["R"]["alpha"])
        self.assertIn(" · waits on review</td>", out["R"]["alpha"])
        self.assertNotIn("g-unknown", re.search(r'<tr[^>]*data-run="r1".*?</tr>', out["R"]["alpha"], re.S).group(0))

    def test_an_unmanaged_run_waiting_on_its_draft_pr_is_a_review_row_not_working(self):
        """sd:11152: an unmanaged repository's `enqueued` run waits on its draft PR: a review row with the PR link,
        counted in review, with no working row, box or state. Review: a draft waits on the operator to mark it ready,
        not on reviewers; a PR row, once its wait is read, covers the run (`inPr`)."""
        url = "https://github.com/example/alpha/pull/9"
        run = {**self.BUILDS["runs"][0], "step": "enqueued", "state": "review", "why": "waits on you to mark its draft pull request ready",
               "pull": url, "builder": False}
        out = self.run_view("open('alpha'); R.alpha = ELS.queue.html;",
                            answers={"/api/queue/builds?show=all": [200, {**self.BUILDS, "runs": [run]}]})
        row = re.search(r'<tr[^>]*data-run="r1".*?</tr>', out["R"]["alpha"], re.S).group(0)
        self.assertNotIn('data-type="working"', row)
        self.assertNotIn("<b>working</b>", row)
        self.assertNotIn("· waits on you", row, "the state says it once")
        self.assertIn(f'<b>waiting on you</b> · mark its draft pull request ready · build r1 · <a href="{url}"', row)
        self.assertIn('<span class="g-warning"', row, "a wait on the operator lights the warning lamp, as a PR row's")
        self.assertIn(f'href="{url}" target="_blank" rel="noopener noreferrer" aria-label="Open the pull request', row)
        self.assertEqual(self.repo_detail(out["R"]["alpha"], "alpha")[1],
                         ' aria-label="suggested off, 0 working, 0 building, 0 next, 1 review, 0 merging, 0 blocked, advisory off, parked off"')
        self.assertIn('title="1 · Review: the lane&#39;s merge review and gate run on the pull request. 1 on you, 0 on reviewers."', out["R"]["alpha"])

    def test_a_run_whose_every_item_waits_on_its_pr_is_its_pr_row_alone(self):
        """sd:9022: a run in the lane plus its item's PR wait drew two rows; pack sd:7859 makes it the PR row alone."""
        run = {**self.BUILDS["runs"][0], "step": "enqueued", "state": "merging", "why": "waits on review"}
        lanes = queue_screen.document(self.connection, now=NOW)
        lanes["prs"] = {"error": "", "rows": [
            {"item": 7, "title": "Seven", "repo": "/repos/alpha", "url": "https://github.com/example/alpha/pull/7",
             "lane": "awaiting_them", "on": "reviewers", "since": NOW, "waited": 60}]}
        out = self.run_view("open('alpha'); R.alpha = ELS.queue.html; R.tally = ELS['queue-tally'].html;",
                            answers={"/api/queue": [200, lanes],
                                     "/api/queue/builds?show=all": [200, {**self.BUILDS, "runs": [run]}]})
        self.assertNotIn('data-run="r1"', out["R"]["alpha"])
        self.assertIn('data-pr="7"', out["R"]["alpha"])
        self.assertNotIn('data-type="working"', out["R"]["alpha"], "its build draws no runner row either")
        self.assertIn("<span>2 PR review: 1 on you, 1 on reviewers</span>", out["R"]["tally"], "item 5's prepared entry too")
        self.assertEqual(self.repo_detail(out["R"]["alpha"], "alpha")[1],
                         ' aria-label="suggested off, 0 working, 0 building, 0 next, 1 review, 0 merging, 0 blocked, advisory off, parked off"')
        # A run with a member that does not wait on a PR keeps its row, unless its pull is that PR row's (sd:9114).
        both = {**run, "pull": "", "items": [*run["items"], {"item": 8, "build": 8, "status": "running",
                                                         "title": "Eight"}]}
        out = self.run_view("open('alpha'); R.alpha = ELS.queue.html;",
                            answers={"/api/queue": [200, lanes],
                                     "/api/queue/builds?show=all": [200, {**self.BUILDS, "runs": [both]}]})
        self.assertIn('data-run="r1"', out["R"]["alpha"])

    def test_an_item_shows_once_beside_a_cancelled_member_or_its_lane_entry(self):
        """sd:9078: three doubles sd:9022 left, each now one row."""
        run = {**self.BUILDS["runs"][0], "step": "enqueued", "state": "merging", "why": "waits on review",
               "items": [{"item": 7, "build": 7, "status": "running", "title": "Seven"},
                         {"item": 8, "build": 8, "status": "cancelled", "title": "Eight"}]}
        pr = {"item": 7, "title": "Seven", "repo": "/repos/alpha", "url": "https://github.com/example/alpha/pull/7",
              "lane": "awaiting_them", "on": "reviewers", "since": NOW, "waited": 60}
        entry = {"state": "merging", "item": 7, "title": "Seven", "step": "prepare", "host": "hub", "claim_age": 30,
                 "lease_until": NOW, "lease_passed": False, "head": "abc1234"}
        lane = {"path": "/repos/alpha", "key": "/repos/alpha", "host": "hub", "runner_merge": "auto", "rows": [entry]}

        def view(prs=(), lanes=(), runs=(), blocked=(), live=()):
            doc = queue_screen.document(self.connection, now=NOW)
            doc["prs"] = {"error": "", "rows": list(prs)}
            doc["lanes"] = [*doc["lanes"], *lanes]
            self.doc["active"]["rows"] = [self.LIVE, *live]
            return self.run_view("open('alpha'); R.alpha = ELS.queue.html;", answers={
                "/api/queue": [200, doc], "/api/queue/builds?show=all": [200, {**self.BUILDS, "runs": list(runs)}],
                "/api/queue/runner": [200, {**self.RUNNER, "blocked": list(blocked)}]})["R"]["alpha"]

        # A) a bundled run whose other member is cancelled: its PR row alone.
        with self.subTest(case="A"):
            html = view(prs=[pr], runs=[run])
            self.assertNotIn('data-run="r1"', html)
            self.assertIn('data-pr="7"', html)
        # B) a run in the lane beside its lane entry: the entry alone.
        done = {**run, "items": [{**m, "status": "done"} for m in run["items"]]}
        with self.subTest(case="B"):
            html = view(lanes=[lane], runs=[done], live=[{**self.LIVE, "item": 7, "repo": "/repos/alpha"}])
            self.assertNotIn('data-run="r1"', html)
            self.assertNotIn('data-id="live:7"', html)
            self.assertIn('data-id="entry:/repos/alpha:7"', html)
        # C) a blocked build beside its lane entry: the entry alone.
        asg = {"id": 70, "lead": 70, "item": 7, "title": "Seven", "repo": "/repos/alpha", "why": "build run ended",
               "since": NOW, "retry": {"allowed": True, "reason": ""}, "cancel": {"allowed": True, "reason": ""}}
        with self.subTest(case="C"):
            html = view(lanes=[lane], blocked=[asg])
            self.assertNotIn('data-asg-row="70"', html)
            self.assertIn('data-id="entry:/repos/alpha:7"', html)
        # D) sd:9114: a run in the lane whose PR is a PR row, a member blocked with no PR row of its own: the PR row
        # alone, matched by the run's pull.
        bundle = {**run, "pull": pr["url"], "items": [{**run["items"][0], "status": "done"},
                                                     {**run["items"][1], "status": "blocked"}]}
        with self.subTest(case="D"):
            html = view(prs=[pr], runs=[bundle])
            self.assertNotIn('data-run="r1"', html)
            self.assertIn('data-pr="7"', html)

    def test_a_retryable_ended_build_keeps_its_row_beside_its_items_pr_wait(self):
        """sd:9761 review: a blocked review-fix build whose item waits on its PR lost its Retry and Send to builder,
        which the PR row does not offer; an ended build with those controls keeps its row."""
        pr = {"item": 50, "title": "Fifty", "repo": "/repos/gamma", "url": "https://github.com/example/gamma/pull/50",
              "lane": "awaiting_them", "on": "reviewers", "since": NOW, "waited": 60}
        doc = queue_screen.document(self.connection, now=NOW)
        doc["prs"] = {"error": "", "rows": [pr]}
        out = self.run_view("open('gamma'); R.html = ELS.queue.html;", search="?show=ended",
                            answers={"/api/queue": [200, doc]})
        self.assertIn('data-pr="50"', out["R"]["html"])
        self.assertIn('data-build="retry" data-run="r0"', out["R"]["html"])
        self.assertIn('data-build="send" data-run="r0"', out["R"]["html"])

    def test_an_item_with_an_open_lane_entry_is_one_row_with_every_filter_on(self):
        """sd:9761: a handed-back cancelled entry, a failed one, the ended run and the open task drew 9748 twice."""
        from sd_dashboard import tasks_screen
        from sd_db import workflow
        n = self.item("Stamp the files", kind="task", priority=3, repo=str(self.checkout))
        workflow.change_status(self.connection, n, "in_progress", who="test", reason="test")
        base = {"item": n, "title": "Stamp the files", "head": "abc1234", "expected_head": "abc1234" * 4,
                "finished": NOW}
        failed = {**base, "state": "blocked", "status": "failed", "step": "prepare", "reason": "review blocking",
                  "who": "builder", "unchanged": True, "failure": None, "log": None, "branch": "build/sd-1"}
        back = {**base, "state": "cancelled", "reason": "handed back to its builder by Fix"}
        doc = queue_screen.document(self.connection, now=NOW)
        doc["lanes"] = [*doc["lanes"], {"path": str(self.checkout), "key": str(self.checkout), "repo": "system",
                                        "lane": "serial", "host": "hub", "runner_merge": "auto",
                                        "rows": [failed, back]}]
        ended = {**self.BUILDS["recent"][0], "run": "r9", "repo": str(self.checkout), "outcome": "done",
                 "items": [{"item": n, "build": 9, "status": "done", "title": "Stamp the files"}],
                 "retry": {**self.BUILDS["recent"][0]["retry"], "bundle": None}}
        entry = f"entry:{self.checkout}:{n}"
        out = self.run_view("open('system'); R.html = ELS.queue.html;"
                            " act('button[data-entry]', { entry: " + json.dumps(entry) + " }); R.details = ELS.details.html;",
                            search="?show=suggested,open,ended",
                            answers={"/api/queue": [200, doc],
                                     "/api/queue/builds?show=all": [200, {**self.BUILDS, "recent": [ended]}],
                                     "/api/tasks": [200, tasks_screen.document(self.connection, now=NOW)]})
        rows = re.findall(rf'<tr class="child"[^>]*>(?:(?!</tr>).)*#{n} Stamp the files', out["R"]["html"], re.S)
        self.assertEqual(len(rows), 1, rows)
        self.assertIn('data-type="blocked"', rows[0])
        # Review of sd:9761: the hidden cancelled entry shares the drawn one's id; its Details must not replace it.
        self.assertIn("Lane entry · blocked", out["R"]["details"])

    def test_a_run_not_in_the_lane_is_its_items_row_in_place_of_its_pr_wait(self):
        """sd:9022 review: a builder fixing an open PR's review is working, not waiting; its row and Cancel stay.
        sd:12787: it is that row alone, which offers Open PR; the PR wait is no second row."""
        lanes = queue_screen.document(self.connection, now=NOW)
        lanes["prs"] = {"error": "", "rows": [
            {"item": 7, "title": "Seven", "repo": "/repos/alpha", "url": "https://github.com/example/alpha/pull/7",
             "lane": "awaiting_them", "on": "you", "since": NOW, "waited": 60}]}
        for state, why in (("working", ""), ("stalled", ""), ("lost", ""), ("waiting", "question 12")):
            with self.subTest(state=state):
                run = {**self.BUILDS["runs"][0], "step": "building", "state": state, "why": why}
                out = self.run_view("open('alpha'); R.alpha = ELS.queue.html;",
                                    answers={"/api/queue": [200, lanes],
                                             "/api/queue/builds?show=all": [200, {**self.BUILDS, "runs": [run]}]})
                self.assertIn('data-run="r1"', out["R"]["alpha"])
                self.assertNotIn('data-pr="7"', out["R"]["alpha"])
                self.assertIn('aria-label="Open the pull request of run r1 on GitHub"', out["R"]["alpha"])
        team = {**self.BUILDS["runs"][0], "run": "t1", "teammate": True, "state": "working", "step": "building"}
        out = self.run_view("open('alpha'); R.alpha = ELS.queue.html;",
                            answers={"/api/queue": [200, lanes],
                                     "/api/queue/builds?show=all": [200, {**self.BUILDS, "runs": [team]}]})
        self.assertIn('data-run="t1"', out["R"]["alpha"])

    def test_a_build_row_that_stands_for_an_items_pr_wait_keeps_its_open_pr_link(self):
        """sd:12787 review: a queued or blocked build, or a run naming no pull, took an item whose PR waits, and
        the PR row was the Queue's only Open PR link. The build's row now carries the wait's link."""
        url = "https://github.com/example/alpha/pull/77"
        lanes = queue_screen.document(self.connection, now=NOW)
        lanes["prs"] = {"error": "", "rows": [
            {"item": 77, "title": "Waits", "repo": "/repos/alpha", "url": url, "lane": "awaiting_you", "on": "you",
             "since": NOW, "waited": 60}]}
        queued = {**self.RUNNER["live"][1], "id": 771, "item": 77, "repo": "/repos/alpha"}
        blocked = {"id": 772, "lead": 772, "item": 77, "title": "Waits", "repo": "/repos/alpha", "why": "build run ended",
                   "since": NOW, "retry": {"allowed": True, "reason": ""}, "cancel": {"allowed": True, "reason": ""}}
        run = {**self.BUILDS["runs"][0], "pull": "", "items": [{"item": 77, "build": 77, "status": "running", "title": "Waits"}]}
        cases = {"queued": {"/api/queue/runner": [200, {"live": [queued]}]},
                 "blocked": {"/api/queue/runner": [200, {"live": [], "blocked": [blocked]}]},
                 "run": {"/api/queue/builds?show=all": [200, {**self.BUILDS, "runs": [run]}]}}
        for case, extra in cases.items():
            with self.subTest(case=case):
                out = self.run_view("open('alpha'); R.alpha = ELS.queue.html;", answers={"/api/queue": [200, lanes], **extra})
                rows = [tr for tr in out["R"]["alpha"].split('<tr class="child"')[1:] if "#77 " in tr]
                self.assertEqual(len(rows), 1, rows)
                self.assertNotIn('data-pr="77"', rows[0])
                self.assertEqual(rows[0].count(f'href="{url}"'), 1, rows[0])

    def test_a_plain_click_on_an_open_pr_link_in_a_selectable_row_opens_it(self):
        """sd:12787 review round 2: a run or lane entry row is selectable (data-id), and the row's click handler
        cancelled a plain click on any link in it, so the Open PR link the row carries in place of the PR row opened
        nothing. A link that opens a new tab is left to the browser; an item link still selects its row."""
        click = ("const hit = (id, a) => { const e = { prevented: false, preventDefault() { this.prevented = true; },"
                 " target: { closest: s => s === 'a' ? a : s === 'tr[data-id]' ? { dataset: { id } } : null } };"
                 " ELS.queue.listeners.click[0](e); return [e.prevented, new URLSearchParams(location.search).get('row')]; };")
        entry = f"entry:{self.checkout}:12"
        self.doc["builders"] = {"rows": [self.BUILDS["runs"][0]], "error": ""}  # Today lists the run, so its row selects
        out = self.run_view(click + f" open('alpha'); R.item = hit('run:r1', {{ target: '' }}); R.shot = hit('{entry}', {{ target: '_blank' }});"
                            f" R.other = hit('{entry}', {{ target: '' }}); R.pr = hit('run:r1', {{ target: '_blank' }});")
        self.assertEqual(out["R"]["item"], [True, "run:r1"], "an item link still selects the row")
        self.assertEqual(out["R"]["shot"], [False, "run:r1"], "a lane entry row's link opens and selects nothing")
        self.assertEqual(out["R"]["other"], [True, entry])
        self.assertEqual(out["R"]["pr"], [False, entry], "Open PR on a run row opens and selects nothing")

    def test_a_row_that_stands_for_two_pr_waits_of_an_item_links_both(self):
        """sd:12787 review round 2: an item with two open pull requests drew two PR rows; the build or prepared
        entry that takes the item carried one link and dropped the other pull's only one."""
        def wait(item, repo, number):
            return {"item": item, "title": "Waits", "repo": repo, "url": f"https://github.com/example/x/pull/{number}",
                    "lane": "awaiting_you", "on": "you", "since": NOW, "waited": 60}
        lanes = queue_screen.document(self.connection, now=NOW)
        lanes["prs"] = {"error": "", "rows": [wait(77, "/repos/alpha", 1), wait(77, "/repos/alpha", 2), wait(77, "/repos/alpha", 2),
                                              wait(5, self.SYSTEM, 3), wait(5, self.SYSTEM, 4)]}
        queued = {**self.RUNNER["live"][1], "id": 771, "item": 77, "repo": "/repos/alpha"}
        out = self.run_view("open('alpha'); R.alpha = ELS.queue.html; open('system'); R.system = ELS.queue.html;",
                            answers={"/api/queue": [200, lanes], "/api/queue/runner": [200, {"live": [queued]}]})
        for html, item, pulls in ((out["R"]["alpha"], 77, (1, 2)), (out["R"]["system"], 5, (3, 4))):
            rows = [tr for tr in html.split('<tr class="child"')[1:] if f"#{item} " in tr]
            self.assertEqual(len(rows), 1, rows)
            for number in pulls:
                self.assertEqual(rows[0].count(f'href="https://github.com/example/x/pull/{number}"'), 1, (item, number))

    def test_a_queued_satellite_build_names_why_its_dispatcher_claims_nothing(self):
        """Review round 5: a queued build the hub leaves queued shows the satellite's reason on its row."""
        builds = {**self.BUILDS, "unclaimed": {"41": "work claims nothing: the load was not read"}}
        out = self.run_view("open('sd'); R.sd = ELS.queue.html;", answers={"/api/queue/builds?show=all": [200, builds]})
        self.assertIn("build 41 · merge · since", out["R"]["sd"])
        self.assertIn(" · work claims nothing: the load was not read</td>", out["R"]["sd"])

    def test_a_closed_bundle_is_named_on_its_queued_builds_and_on_its_run(self):
        """sd:14119: a closed press's queued rows name the items that build together, and its run says it
        is closed; an open row says neither."""
        builds, runner = json.loads(json.dumps(self.BUILDS)), json.loads(json.dumps(self.RUNNER))
        out = self.run_view("open('sd'); R.sd = ELS.queue.html; open('alpha'); R.alpha = ELS.queue.html;")
        self.assertNotIn("closed bundle", out["R"]["sd"] + out["R"]["alpha"])
        runner["live"][1]["closed"] = [41, 42, 43]
        builds["runs"][0]["closed"] = [7, 8]
        out = self.run_view("open('sd'); R.sd = ELS.queue.html; open('alpha'); R.alpha = ELS.queue.html;",
                            answers={"/api/queue/builds?show=all": [200, builds], "/api/queue/runner": [200, runner]})
        self.assertIn(" · closed bundle: sd:41, sd:42, sd:43</td>", out["R"]["sd"])
        self.assertRegex(out["R"]["alpha"], r"<b>stalled</b> · build r1 (?:(?!</td>).)* · closed bundle</td>")

    def test_the_working_rows_hold_live_items_build_runs_the_lane_builders_and_free_builds(self):
        out = self.run_view("open('system'); R.system = ELS.queue.html; open('alpha'); R.alpha = ELS.queue.html;"
                            " open('sd'); R.sd = ELS.queue.html; R.count = OUT.counts.queue;")
        self.assertIn('data-id="live:40"', out["R"]["system"])
        self.assertIn("worktree pack-40", out["R"]["system"])
        self.assertIn("<code>", out["R"]["system"], "a builder's gate in the lane is a working row")
        self.assertIn("<b>stalled</b> · build r1", out["R"]["alpha"])
        self.assertIn('data-build="cancel" data-run="r1"', out["R"]["alpha"])
        self.assertIn("tail -f &#39;/logs/r1.jsonl&#39;", out["R"]["alpha"])
        self.assertIn('href="https://github.com/example/alpha/pull/7"', out["R"]["alpha"])
        # Build 7 is run r1's: it shows once, as the run.
        self.assertNotIn("build 7 ·", out["R"]["alpha"])
        self.assertIn("<b>queued</b> · build 41", out["R"]["sd"])
        self.assertEqual(out["R"]["count"], 10)

    def test_the_building_box_counts_only_runs_that_hold_a_builder_and_rows_show_review_rounds(self):
        # pack sd:10306 (operator 2026-11-24): working counts queued builds and waiting runs too, so it read more
        # builds than ran. Building counts the working and stalled runs alone; each member shows its blocking rounds.
        builds, runner = json.loads(json.dumps(self.BUILDS)), json.loads(json.dumps(self.RUNNER))
        builds["runs"][0]["items"][0].update(reviews=4, bundle=True)
        builds["runs"].append({**builds["runs"][0], "run": "r2", "state": "waiting", "builder": False, "why": "an open question asks",
                               "items": [{"item": 8, "build": 8, "status": "running", "title": "Eight", "reviews": 1}],
                               "cancel": {**builds["runs"][0]["cancel"], "build": 8}})
        runner["live"].append({**runner["live"][1], "id": 42, "item": 42, "repo": "/repos/alpha", "title": "Waits a slot"})
        out = self.run_view("open('alpha'); R.html = ELS.queue.html;",
                            answers={"/api/queue/builds?show=all": [200, builds], "/api/queue/runner": [200, runner]})
        self.assertEqual(self.repo_detail(out["R"]["html"], "alpha")[1],
                         ' aria-label="suggested off, 2 working, 1 building, 0 next, 0 review, 0 merging, 0 blocked, advisory off, parked off"')
        # Operator 2026-11-24: a row in building is not also in working; one box mentions it.
        self.assertIn('#7 Seven</a> <span class="via" title="4 rounds ended on blockers: builder reviews, gates and lane reviews; '
                      'the bundle&#39;s builder rounds are noted on this lead item">'
                      '· 4 reviews</span>', out["R"]["html"])
        self.assertIn("#8 Eight</a> <span", out["R"]["html"])
        self.assertIn("· 1 review</span>", out["R"]["html"])

    def test_an_item_waiting_on_its_pull_request_is_blocked_by_it_not_working(self):
        # pack sd:7859 (operator 2026-11-06): live item 40's PR waits on the operator, item 44's on reviewers. Each is a
        # blocked row naming who it waits on and for how long; item 40 is no working row, and no suggested row either.
        lanes = queue_screen.document(self.connection, now=NOW)
        lanes["prs"] = {"error": "", "rows": [
            {"item": 40, "title": "Live work", "repo": "~/repos/example/system", "url": "https://github.com/example/system/pull/40",
             "lane": "awaiting_you", "on": "you", "since": "2026-09-06T11:00:00+00:00", "waited": 3600},
            {"item": 44, "title": "Reviewed", "repo": "~/repos/example/system", "url": "https://github.com/example/system/pull/44",
             "lane": "awaiting_them", "on": "reviewers", "since": "2026-09-06T10:00:00+00:00", "waited": 7260}]}
        self.doc["queues"]["suggested"] = [{"id": 40, "repo": "~/repos/example/system", "title": "Live work", "status": "in_progress",
                                            "why": "planned", "due": "2026-09-08", "priority": 1}]
        out = self.run_view("open('system'); R.html = ELS.queue.html; R.kids = kids();", search="?show=suggested",
                            answers={"/api/queue": [200, lanes]})
        html = out["R"]["html"]
        self.assertNotIn('data-id="live:40"', html)
        self.assertNotIn('data-type="suggested" data-item="40"', html)
        rows = dict(re.findall(r'<tr class="child" data-type="blocked" data-pr="(\d+)">(.*?)</tr>', html, re.S))
        self.assertEqual(sorted(rows), ["40", "44"])
        self.assertIn('<span class="g-warning" aria-hidden="true">■</span><span class="sr">needs you · </span>blocked', rows["40"])
        self.assertIn("<b>blocked: PR</b> · on you · waited 1h 0m", rows["40"])
        self.assertIn('href="https://github.com/example/system/pull/40"', rows["40"])
        self.assertIn('<span class="sr">waiting · </span>blocked', rows["44"])
        self.assertIn("<b>blocked: PR</b> · on reviewers · waited 2h 1m", rows["44"])
        self.assertEqual(out["R"]["kids"].count("working"), 2, "the lane builders stay; the live item is gone")
        self.assertIn('aria-label="0 suggested, 2 working, 0 building, 2 next, 3 review, 1 merging, 1 blocked, advisory off, parked off"', html)

    def test_a_pull_request_waiting_on_a_required_check_names_it_and_is_not_on_reviewers(self):
        """sd:15449: a pull blocked only by a required status that never posted, on a branch needing no approval,
        says what it waits on and counts in neither you nor reviewers."""
        lanes = queue_screen.document(self.connection, now=NOW)
        lanes["prs"] = {"error": "", "rows": [
            {"item": 44, "title": "Gated", "repo": "~/repos/example/system", "url": "https://github.com/example/system/pull/44",
             "lane": "awaiting_them", "on": "checks", "checks": ["sd/local-gate"], "since": "2026-09-06T10:00:00+00:00",
             "waited": 7260}]}
        out = self.run_view("open('system'); R.html = ELS.queue.html; R.tally = ELS['queue-tally'].html;",
                            answers={"/api/queue": [200, lanes]})
        rows = dict(re.findall(r'<tr class="child" data-type="blocked" data-pr="(\d+)">(.*?)</tr>', out["R"]["html"], re.S))
        self.assertIn("<b>blocked: PR</b> · on sd/local-gate · waited 2h 1m", rows["44"])
        self.assertIn("2 PR review: 1 on you, 0 on reviewers, 1 on checks", out["R"]["tally"], "beside the fixture's own")
        self.assertIn("0 on reviewers, 1 on checks.", out["R"]["html"])

    def test_an_unlinked_pull_request_row_says_approx_and_draft(self):
        """sd:8116: a draft and an approximate wait say so on the row."""
        lanes = queue_screen.document(self.connection, now=NOW)
        lanes["prs"] = {"error": "", "rows": [
            {"item": None, "title": "Unlinked", "repo": "~/repos/example/system", "url": "https://github.com/example/system/pull/5",
             "lane": "awaiting_you", "on": "you", "since": "2026-09-06T11:00:00+00:00", "waited": 3600,
             "approximate": True, "draft": True, "stale": False}]}
        out = self.run_view("open('system'); R.html = ELS.queue.html;", answers={"/api/queue": [200, lanes]})
        row = re.search(r'<tr class="child" data-type="blocked" data-pr="https://github.com/example/system/pull/5">(.*?)</tr>',
                        out["R"]["html"], re.S)[1]
        self.assertIn("<b>blocked: PR</b> · on you · waited 1h 0m", row)
        self.assertIn(" · draft · approx.", row)

    def test_an_unlinked_pull_request_row_links_under_its_slug_not_its_key(self):
        # sd:9258 round 3: the row groups under the repo key and its link says the GitHub slug and number.
        lanes = queue_screen.document(self.connection, now=NOW)
        lanes["prs"] = {"error": "", "rows": [
            {"item": None, "title": "Unlinked", "repo": "~/repos/example/system", "slug": "example/system",
             "url": "https://github.com/example/system/pull/5", "lane": "awaiting_you", "on": "you",
             "since": "2026-09-06T11:00:00+00:00", "waited": 3600, "approximate": True, "draft": False, "stale": False}]}
        out = self.run_view("open('system'); R.html = ELS.queue.html;", answers={"/api/queue": [200, lanes]})
        self.assertIn('rel="noopener noreferrer">example/system#5 Unlinked</a>', out["R"]["html"])

    def test_a_stale_pull_request_row_says_so_and_counts_in_no_box(self):
        """sd:8116 (a): a reading over a day old waits on no one: no review or blocked count and no lamp; the row says so."""
        lanes = queue_screen.document(self.connection, now=NOW)
        lanes["prs"] = {"error": "", "rows": [
            {"item": None, "title": "Old", "repo": "~/repos/example/solo", "url": "https://github.com/example/solo/pull/5",
             "lane": "awaiting_you", "on": None, "since": "2026-09-01T11:00:00+00:00", "waited": None,
             "approximate": True, "draft": False, "stale": True}]}
        out = self.run_view("R.closed = ELS.queue.html; open('solo'); R.open = ELS.queue.html; R.tally = ELS['queue-tally'].html;",
                            answers={"/api/queue": [200, lanes]})
        self.assertEqual(self.repo_detail(out["R"]["closed"], "solo")[1],
                         ' aria-label="suggested off, 0 working, 0 building, 0 next, 0 review, 0 merging, 0 blocked, advisory off, parked off"')
        self.assertIn("<b>PR not read for a day</b>", out["R"]["open"])
        self.assertIn("<span>1 PR review: 1 on you, 0 on reviewers</span>", out["R"]["tally"], "item 5's prepared entry alone")
        self.assertIn("<span>1 blocked</span>", out["R"]["tally"],
                      "item 4's skipped entry; item 5 counts in PR review alone (sd:12787)")

    def test_pr_review_waits_count_split_on_you_and_on_reviewers(self):
        # pack sd:8005 (operator 2026-11-07): PR waits folded into the blocked box and the tally with lane failures.
        # The tally counts them apart, split by who they wait on; pack sd:8083 moves each repo's to its review box.
        lanes = queue_screen.document(self.connection, now=NOW)
        lanes["prs"] = {"error": "", "rows": [
            {"item": 40, "title": "Live work", "repo": "~/repos/example/system", "url": "https://github.com/example/system/pull/40",
             "lane": "awaiting_you", "on": "you", "since": "2026-09-06T11:00:00+00:00", "waited": 3600},
            {"item": 44, "title": "Reviewed", "repo": "~/repos/example/system", "url": "https://github.com/example/system/pull/44",
             "lane": "awaiting_them", "on": "reviewers", "since": "2026-09-06T10:00:00+00:00", "waited": 7260},
            {"item": 5, "title": "Prepared only", "repo": "~/repos/example/system", "url": "https://github.com/example/system/pull/5",
             "lane": "awaiting_them", "on": "reviewers", "since": "2026-09-06T10:00:00+00:00", "waited": 7200}]}
        out = self.run_view("R.html = ELS.queue.html; R.tally = ELS['queue-tally'].html;", answers={"/api/queue": [200, lanes]})
        self.assertIn("<span>3 PR review: 1 on you, 2 on reviewers</span>", out["R"]["tally"])
        system = re.search(rf'<tr class="repo" data-repo="{re.escape(str(self.checkout))}".*?</tr>', out["R"]["html"], re.S).group(0)
        self.assertIn('<span class="pip caution" title="3 · Review: the lane&#39;s merge review and gate run on the pull request. 1 on you, 2 on reviewers.">3</span>', system)
        self.assertIn('<td class="num"></td>', system, "the review box says it; the num cell repeats nothing")
        out = self.run_view("R.tally = ELS['queue-tally'].html;")
        self.assertIn("<span>1 PR review: 1 on you, 0 on reviewers</span>", out["R"]["tally"],
                      "no PR wait: item 5's prepared entry alone (sd:12787)")

    def test_the_review_box_counts_approved_pull_requests_in_green(self):
        """sd:12237: the review box keeps its total and shows the approved ones as a green count, in its title and label."""
        lanes = queue_screen.document(self.connection, now=NOW)

        def pr(item, on, approved):
            return {"item": item, "title": f"PR {item}", "repo": "~/repos/example/system", "on": on, "approved": approved,
                    "url": f"https://github.com/example/system/pull/{item}", "lane": "awaiting_them",
                    "since": "2026-09-06T10:00:00+00:00", "waited": 60}

        def system(rows):
            lanes["prs"] = {"error": "", "rows": rows}
            out = self.run_view("R.html = ELS.queue.html;", answers={"/api/queue": [200, lanes]})
            found = re.search(rf'<tr class="repo" data-repo="{re.escape(str(self.checkout))}".*?</tr>', out["R"]["html"], re.S)
            assert found is not None
            return found.group(0)

        # Item 5's PR row stands in for its prepared entry, on you (sd:12787).
        one = system([pr(5, "reviewers", True), pr(44, "reviewers", False)])
        self.assertIn('<span class="pip on" title="2 · Review: the lane&#39;s merge review and gate run on the pull request. 0 on you, 2 on reviewers,'
                      ' 1 approved.">2<b class="ok">1</b></span>', one)
        self.assertIn("2 review (1 approved)", one)
        self.assertIn('aria-label="Only the 2 review rows, 1 approved"', one)
        none = system([pr(5, "reviewers", False), pr(44, "reviewers", False)])
        self.assertNotIn('class="ok"', none)
        self.assertNotIn("approved", none)
        every = system([pr(5, "reviewers", True), pr(44, "reviewers", True)])
        self.assertIn('<span class="pip ok" title="2 · Review: the lane&#39;s merge review and gate run on the pull request. 0 on you, 2 on reviewers,'
                      ' 2 approved.">2<b class="ok">2</b></span>', every)
        mine = system([pr(40, "you", True), pr(44, "reviewers", True)])
        self.assertIn('<span class="pip caution"', mine, "a PR on you keeps the caution lamp over green")

    def test_the_tally_counts_in_the_boxes_order_with_pr_waits_before_merging(self):
        """sd:11499 (operator 2026-12-01): the tally above the table reads as a repo row's boxes do, left to right:
        as work moves (sd:15969), then blocked and parked."""
        from sd_dashboard import tasks_screen
        made = self.item("Parked one", kind="task", priority=4, repo=str(self.checkout))
        self.connection.execute("UPDATE item SET status = 'parked', fields = json_set(COALESCE(fields, '{}'), '$.park', json_object('from', status, 'at', ?)) WHERE id = ?", (NOW, made))
        lanes = queue_screen.document(self.connection, now=NOW)
        lanes["prs"] = {"error": "", "rows": [
            {"item": 40, "title": "Live work", "repo": "~/repos/example/system",
             "url": "https://github.com/example/system/pull/40", "lane": "awaiting_you", "on": "you",
             "since": "2026-09-06T11:00:00+00:00", "waited": 3600}]}
        answers = {"/api/queue": [200, lanes], "/api/tasks": [200, tasks_screen.document(self.connection, now=NOW)]}
        out = self.run_view("R.tally = ELS['queue-tally'].html;", answers=answers, search="?show=parked")
        words = [text.split()[1] for text in re.findall(r">(\d+ [^<]+)</(?:span|a)>", out["R"]["tally"])]
        # sd:15969: the PR waits (the review box) stand right before merging.
        # sd:14284: building apart from working, as the boxes split them.
        self.assertEqual(words, ["parked", "working", "building", "next", "PR", "merging", "blocked"], out["R"]["tally"])

    def test_the_tally_counts_parked_tasks_and_opens_the_tasks_parked_chip(self):
        """sd:8953: parked was a flag, a status since sd:11275; the Queue tally counts the parked tasks Tasks reads
        (`backlog_items(parked=True)`) and links to Tasks' Parked chip."""
        from sd_dashboard import tasks_screen
        for title in ("Parked one", "Parked two", "Still open"):
            made = self.item(title, kind="task", priority=4, repo=str(self.checkout))
            if title.startswith("Parked"):
                self.connection.execute("UPDATE item SET status = 'parked', fields = json_set(COALESCE(fields, '{}'), '$.park', json_object('from', status, 'at', ?)) WHERE id = ?", (NOW, made))
        answers = {"/api/tasks": [200, tasks_screen.document(self.connection, now=NOW)]}
        out = self.run_view("R.tally = ELS['queue-tally'].html;", answers=answers, search="?show=parked")
        self.assertIn('<a href="/tasks?parked=1&amp;realm=all">2 parked</a>', out["R"]["tally"])
        # sd:14284 review: with Parked off its boxes say '–', so the tally, which adds them up, says nothing.
        off = self.run_view("R.tally = ELS['queue-tally'].html;", answers=answers)
        self.assertNotIn("parked", off["R"]["tally"])
        none = self.run_view("R.tally = ELS['queue-tally'].html;")
        self.assertNotIn("parked", none["R"]["tally"], "no parked task, no tile")

    def test_the_header_counts_add_up_to_the_shown_repos_boxes(self):
        """sd:14284: the tally said 4 working where the boxes said 3 working and 1 building, counted parked
        tasks no box holds (no repo), and Advisories counted /api/now's ids, not the Adv boxes. Each header
        count is the sum of its box over the repos shown, under no filter text and under one."""
        from sd_dashboard import tasks_screen
        made = {}
        for title, repo in (("Parked here", str(self.checkout)), ("Parked nowhere", None),
                            ("Advisory here", str(self.checkout)), ("Advisory nowhere", None)):
            made[title] = self.item(title, kind="task", priority=4, repo=repo)
            if title.startswith("Parked"):
                self.connection.execute("UPDATE item SET status = 'parked', fields = json_set(COALESCE(fields, '{}'),"
                                        " '$.park', json_object('from', status, 'at', ?)) WHERE id = ?", (NOW, made[title]))
            else:
                self.connection.execute("UPDATE item SET source = 'task-ref', external_id = ? WHERE id = ?",
                                        (f"advisory:sd:{made[title]}", made[title]))
        ids = [made["Advisory here"], made["Advisory nowhere"]]
        self.doc["advisories"] = {"key": "dashboard.queue_advisories", "ids": ids, "row": "on", "show": True, "error": ""}
        answers = {"/api/tasks": [200, tasks_screen.document(self.connection, now=NOW)]}
        read = "R.html = ELS.queue.html; R.tally = ELS['queue-tally'].html; R.filters = ELS['queue-filters'].html;"
        # A filter that is off: its count is what its press lists, so press it, read the boxes, press it back.
        pressed = "for (const v of ['suggested', 'parked', 'ended']) { press(v); await flush(); R[v] = ELS.queue.html; press(v); await flush(); }"
        typed = "document.dispatchEvent(new CustomEvent('shell:filter', { detail: { q: 'ready 60', view: 'queue' } })); await flush();"

        def sums(html):
            boxes: dict[str, int] = {}
            for label in re.findall(r'<tr class="repo".*?<td class="detail[^"]*" aria-label="([^"]*)"', html, re.S):
                for n, word in re.findall(r"(\d+) (\w+)", label):
                    boxes[word] = boxes.get(word, 0) + int(n)
            return boxes
        # sd:14284 review, class: a header count over repos the view does not list. "ready 60" matches only
        # system's suggested row, so with Suggested off no repo is listed and the tally counts nothing.
        for name, body, search in (("no filter text", read, "?show=suggested,parked"),
                                   ("filter text", typed + read, "?show=suggested,parked"),
                                   ("filter text, its only match hidden", typed + read, "?show=parked"),
                                   ("no filter text, Suggested and Parked off", read, "?show=")):
            with self.subTest(name):
                out = self.run_view(body + pressed, answers=answers, search=search)
                boxes = sums(out["R"]["html"])
                tally = {word: int(n) for n, word in re.findall(r">(\d+) (\w+)[^<]*</(?:span|a)>", out["R"]["tally"])}
                tally["review"] = tally.pop("PR", 0)
                self.assertEqual({k: v for k, v in tally.items() if v},
                                 {k: v for k, v in boxes.items() if v and k not in ("advisory", "suggested")},
                                 out["R"]["tally"])
                for v in ("suggested", "advisory", "parked"):
                    seg = re.search(rf'data-v="{v}"[^>]*>[^<]*<span class="n">(\d+)</span>', out["R"]["filters"])
                    assert seg is not None, (v, out["R"]["filters"])
                    on = v == "advisory" or v in search
                    self.assertEqual(int(seg.group(1)), (boxes if on else sums(out["R"][v])).get(v, 0),
                                     (v, out["R"]["filters"]))
                # Ended builds is no box: its count is the ended rows its press shows, which filter text lists.
                ended = re.search(r'data-v="ended"[^>]*>[^<]*<span class="n">(\d+)</span>', out["R"]["filters"])
                assert ended is not None, out["R"]["filters"]
                if "ready 60" in body:
                    self.assertEqual(int(ended.group(1)), out["R"]["ended"].count('data-type="ended"'), out["R"]["filters"])
                else:
                    self.assertGreater(int(ended.group(1)), 0, "the fixture has ended rows to count")

    def external_answers(self):
        """sd:13784: a jira: and a github: issue item, each with a shadow row, one jira: item no shadow row names,
        and a plain task, all open in the system checkout."""
        from sd_dashboard import tasks_screen
        repo = str(self.checkout)
        refs = {"Jira one": "jira:ABC-1", "GitHub one": "github:example/widget#7", "Jira unsynced": "jira:ABC-2",
                "Plain one": None}
        while self.item("Filler, no repo") < 100:  # past the lane fixture's item numbers, which its entries take
            pass
        made = {}
        for title, ref in refs.items():
            made[title] = self.item(title, kind="task", priority=3, repo=repo)
            if ref:
                self.connection.execute("UPDATE item SET source = 'task-ref', external_id = ? WHERE id = ?",
                                        (ref, made[title]))
        for tracker, repo_name, url, number, author, assignee in (
                ("jira", "ABC", "https://jira.example.test/browse/ABC-1", None, "reporter-a", "owner-a"),
                # ABC-10 must not answer for ABC-1 or ABC-2: the key matches whole.
                ("jira", "ABC", "https://jira.example.test/browse/ABC-10", None, "someone-else", "nobody"),
                ("github", "Example/Widget", "https://github.com/Example/Widget/issues/7", 7, "author-g", "owner-g")):
            self.connection.execute(
                "INSERT INTO shadow (tracker, repo, url, number, kind, author, assignee, first_seen, last_seen)"
                " VALUES (?, ?, ?, ?, 'issue', ?, ?, ?, ?)", (tracker, repo_name, url, number, author, assignee, NOW, NOW))
        return made, {"/api/tasks": [200, tasks_screen.document(self.connection, now=NOW)]}

    def test_external_is_off_by_default_and_hides_jira_and_github_issue_rows(self):
        """sd:13784 (operator 2026-12-12): an External Show filter, last, off by default; off, a Jira or GitHub issue
        item is no row; on, each shows its creator and owner, unknown where no shadow row says (ruling #127200)."""
        made, answers = self.external_answers()
        view = "open('system'); R.html = ELS.queue.html; R.filters = ELS['queue-filters'].html;"
        out = self.run_view(view + " press('external'); R.on = ELS.queue.html; R.onFilters = ELS['queue-filters'].html;",
                            search="?show=open", answers=answers)
        order = re.findall(r'data-f="qshow" data-v="(\w+)"', out["R"]["filters"])
        self.assertEqual(order[-1], "external", order)
        external = re.search(r'<button type="button" data-f="qshow" data-v="external"[^>]*>[^<]*</button>',
                             out["R"]["filters"])
        assert external is not None, out["R"]["filters"]
        self.assertIn('aria-pressed="false"', external[0])
        rows = lambda html: {n: [tr for tr in html.split('<tr class="child"')[1:] if f'data-item="{n}"' in tr]  # noqa: E731
                             for n in made.values()}
        off = rows(out["R"]["html"])
        self.assertEqual(len(off[made["Plain one"]]), 1)
        for title in ("Jira one", "GitHub one", "Jira unsynced"):
            self.assertEqual(off[made[title]], [], title)
        self.assertEqual(out["urls"][-1], {"show": "open,external"})
        on = rows(out["R"]["on"])
        self.assertIn("by reporter-a · owner owner-a", on[made["Jira one"]][0])
        self.assertIn("by author-g · owner owner-g", on[made["GitHub one"]][0])
        self.assertIn("by unknown · owner unknown", on[made["Jira unsynced"]][0])
        self.assertNotIn("owner", on[made["Plain one"]][0])

    def test_external_in_the_show_key_turns_it_on_at_load(self):
        """sd:13784: ?show= keeps External, as it keeps Parked."""
        made, answers = self.external_answers()
        out = self.run_view("open('system'); R.html = ELS.queue.html;", search="?show=open,external", answers=answers)
        self.assertIn(f'data-item="{made["GitHub one"]}"', out["R"]["html"])

    COUNT = ("const count = v => ELS['queue-filters'].listeners.click[0]({ target: { closest: s =>"
             " s === 'button[data-f=\"qshow\"]' ? { dataset: { v } } : s === '.n' ? {} : null } });"
             # Every repo's child rows of one type: each repo opened in turn, so a count that spans repos is matched.
             " const every = t => keys().flatMap(k => { open(k); const got = kids().filter(x => x === t); open(k);"
             " return got; }).length;"
             " const shown = v => { const m = ELS['queue-filters'].html.match(new RegExp('data-v=\"' + v +"
             " '\"[^>]*>[^<]*<span class=\"n\">(\\\\d+)</span>')); return m ? Number(m[1]) : null; };")

    def external_counts(self):
        """sd:13784 review fixture: external_answers' open items, a parked Jira item and a parked plain one, and
        one suggestion of each kind, all in the system checkout; no other suggestion."""
        from sd_dashboard import tasks_screen
        made, _ = self.external_answers()
        for title, ref in (("Parked Jira", "jira:ABC-5"), ("Parked plain", None)):
            made[title] = self.item(title, kind="task", priority=4, repo=str(self.checkout))
            self.connection.execute("UPDATE item SET status = 'parked', fields = json_set(COALESCE(fields, '{}'),"
                                    " '$.park', json_object('from', status, 'at', ?)) WHERE id = ?", (NOW, made[title]))
            if ref:
                self.connection.execute("UPDATE item SET source = 'task-ref', external_id = ? WHERE id = ?",
                                        (ref, made[title]))
        self.doc["queues"]["suggested"] = [
            {"id": made[t], "repo": str(self.checkout), "title": t, "status": "ready", "why": "ready", "due": None,
             "priority": 3, "since": NOW} for t in ("Jira one", "Plain one")]
        return made, {"/api/tasks": [200, tasks_screen.document(self.connection, now=NOW)]}

    def test_a_count_press_keeps_external_as_it_was(self):
        """sd:13784 review: a press on a Show filter's count cleared External with the row-type filters. With
        ?show=suggested,external and a Jira task the only suggestion, Suggested 1 then showed no row. The press
        keeps External as it was, on or off."""
        from sd_dashboard import tasks_screen
        made, _ = self.external_answers()
        self.doc["queues"]["suggested"] = [{"id": made["Jira one"], "repo": str(self.checkout), "title": "Jira one",
                                            "status": "ready", "why": "ready", "due": None, "priority": 3,
                                            "since": NOW}]
        answers = {"/api/tasks": [200, tasks_screen.document(self.connection, now=NOW)]}
        out = self.run_view(self.COUNT + " R.n = shown('suggested'); count('suggested'); open('system');"
                            " R.html = ELS.queue.html; R.filters = ELS['queue-filters'].html;",
                            search="?show=suggested,external", answers=answers)
        self.assertEqual(out["R"]["n"], 1)
        self.assertIn(f'data-type="suggested" data-item="{made["Jira one"]}"', out["R"]["html"])
        self.assertIn('data-v="external" aria-pressed="true"', out["R"]["filters"])
        self.assertEqual(out["urls"][-1], {"show": "suggested,external"})
        off = self.run_view(self.COUNT + " count('suggested'); R.filters = ELS['queue-filters'].html;",
                            search="?show=suggested,open", answers=answers)
        self.assertIn('data-v="external" aria-pressed="false"', off["R"]["filters"])
        self.assertEqual(off["urls"][-1], {"show": "suggested"})

    def test_all_items_count_leaves_out_the_issue_items_external_hides(self):
        """sd:13784 review: with External off (?show=open, the fixture's three issue items and one plain item),
        All items said 4 and showed 1 row. It counts the open rows External lets show; on, all four. With All
        items off its count still follows External (codex advisory: the Queue had no row to show)."""
        made, answers = self.external_answers()
        self.doc["queues"]["suggested"] = []
        for search, want in (("?show=open", 1), ("?show=open,external", 4), ("?show=", 1), ("?show=external", 4)):
            with self.subTest(search=search):
                out = self.run_view(self.COUNT + " R.n = shown('open'); count('open'); await flush(); await flush();"
                                    " await flush(); R.rows = every('open');", search=search, answers=answers)
                self.assertEqual(out["R"]["n"], want)
                self.assertEqual(out["R"]["rows"], want, "the count press shows the rows it counted")

    def test_each_filter_count_equals_the_rows_its_press_shows_external_on_or_off(self):
        """sd:13784 review, class: Queue counts and External disagree. Each Show filter with a count (All items,
        Ended builds, Suggested, Parked), External off and on: the count equals the rows its press shows, and the
        press keeps External as it was."""
        made, answers = self.external_counts()
        want = {False: {"open": 1, "suggested": 1, "parked": 1}, True: {"open": 4, "suggested": 2, "parked": 2}}
        for ext in (False, True):
            for v in ("open", "ended", "suggested", "parked"):
                # sd:13977: All items' press turns Suggested off, so its count holds the suggested items too.
                search = "?show=open,ended,suggested,parked" + (",external" if ext else "")
                with self.subTest(external=ext, count=v):
                    out = self.run_view(self.COUNT + f" R.n = shown('{v}'); count('{v}'); await flush(); await flush();"
                                        f" await flush(); R.rows = every('{v}'); R.filters = ELS['queue-filters'].html;",
                                        search=search, answers=answers)
                    self.assertEqual(out["R"]["n"], out["R"]["rows"])
                    if v in want[ext]:
                        self.assertEqual(out["R"]["n"], want[ext][v])
                    self.assertIn(f'data-v="external" aria-pressed="{str(ext).lower()}"', out["R"]["filters"])

    def test_an_issue_row_names_its_creator_and_owner_from_the_shadow_row(self):
        """sd:13784 ruling #127200: /api/tasks and Details carry `external` from the shadow row the ref names,
        matched whole (ABC-10 is not ABC-1), the GitHub repository in any case; empty or two rows is unknown."""
        from sd_dashboard import tasks_screen
        made, _ = self.external_answers()
        self.connection.execute(
            "INSERT INTO shadow (tracker, repo, url, number, kind, author, assignee, first_seen, last_seen)"
            " VALUES ('jira', 'ABC', 'https://other.example.test/browse/ABC-3', NULL, 'issue', '  ', NULL, ?, ?)",
            (NOW, NOW))
        empty = self.item("Jira empty", kind="task", priority=3, repo=str(self.checkout))
        self.connection.execute("UPDATE item SET source = 'task-ref', external_id = 'jira:ABC-3' WHERE id = ?", (empty,))
        rows = {r["id"]: r for r in tasks_screen.document(self.connection, now=NOW)["rows"]}
        self.assertEqual(rows[made["Jira one"]]["external"], {"by": "reporter-a", "owner": "owner-a"})
        self.assertEqual(rows[made["GitHub one"]]["external"], {"by": "author-g", "owner": "owner-g"})
        self.assertEqual(rows[made["Jira unsynced"]]["external"], {"by": "unknown", "owner": "unknown"})
        self.assertEqual(rows[empty]["external"], {"by": "unknown", "owner": "unknown"})
        self.assertIsNone(rows[made["Plain one"]]["external"])
        details = tasks_screen.details(self.connection, made["Jira one"], now=NOW)
        self.assertEqual(details["row"]["external"], {"by": "reporter-a", "owner": "owner-a"})
        # A ref two shadow rows answer for (two Jira sites) names neither person.
        self.connection.execute(
            "INSERT INTO shadow (tracker, repo, url, number, kind, author, assignee, first_seen, last_seen)"
            " VALUES ('jira', 'ABC', 'https://second.example.test/browse/ABC-1', NULL, 'issue', 'x', 'y', ?, ?)",
            (NOW, NOW))
        rows = {r["id"]: r for r in tasks_screen.document(self.connection, now=NOW)["rows"]}
        self.assertEqual(rows[made["Jira one"]]["external"], {"by": "unknown", "owner": "unknown"})

    TICKS = "var TICKS = []; setInterval = f => TICKS.push(f);\n"  # the 30 s read: the tasks read alone

    @staticmethod
    def tick(doc, key, status=200):
        return (f" window.shell.view.current = () => 'queue'; QDOCS['/api/tasks'] = [{status}, {json.dumps(doc)}];"
                f" TICKS[0](); await flush(); await flush(); await flush(); R.{key} = ELS.details.html;")

    def test_details_owner_follows_a_tracker_sync_at_the_same_revision(self):
        """sd:13977: a tracker sync writes the shadow row, not the item, so the revision holds. The row the
        Details read kept (SROW) was dropped only at another revision: Details still named the old owner.
        Lane review: the first owner change dropped SROW, so the next tasks read had no row to compare and
        the change back was missed. The 30 s read is the tasks read alone: no Details read draws for it."""
        from sd_dashboard import tasks_screen
        made, answers = self.external_answers()
        n = made["Jira one"]
        answers[f"/api/tasks/{n}"] = [200, tasks_screen.details(self.connection, n, now=NOW)]
        first, synced = {r["id"]: r for r in answers["/api/tasks"][1]["rows"]}[n]["revision"], {}
        for owner in ("owner-b", "owner-a", "owner-c"):
            self.connection.execute("UPDATE shadow SET assignee = ? WHERE url LIKE '%/ABC-1'", (owner,))
            synced[owner] = tasks_screen.document(self.connection, now=NOW)
            self.assertEqual({r["id"]: r for r in synced[owner]["rows"]}[n]["revision"], first, "the sync moves no revision")
        out = self.run_view(self.PICK.replace("ID", str(n)) + " R.before = ELS.details.html;"
                            f" QDOCS['/api/tasks'] = [200, {json.dumps(synced['owner-b'])}]; refresh(); await flush(); await flush();"
                            " await flush(); R.after = ELS.details.html;" + self.tick(synced["owner-a"], "back")
                            + self.tick(synced["owner-c"], "third"), search="?show=open,external", answers=answers,
                            before=self.TICKS)
        self.assertIn("owner owner-a", out["R"]["before"])
        self.assertIn("owner owner-b", out["R"]["after"])
        self.assertIn("owner owner-a", out["R"]["back"], "the second sync, back to the first owner")
        self.assertIn("owner owner-c", out["R"]["third"])

    def test_a_details_read_newer_than_the_tasks_read_keeps_its_owner(self):
        """sd:13977 review, class: a kept Details row dropped against an older tasks read. The list read says
        owner-a; a sync, then the Details read says owner-b. A filter press (qAdopt) or a Today read whose
        tasks read has not answered (adopt) compared the old list with it and drew owner-a again."""
        from sd_dashboard import tasks_screen
        made, answers = self.external_answers()
        n = made["Jira one"]
        self.connection.execute("UPDATE shadow SET assignee = 'owner-b' WHERE url LIKE '%/ABC-1'")
        answers[f"/api/tasks/{n}"] = [200, tasks_screen.details(self.connection, n, now=NOW)]
        # The tasks read, and a second Details read that would draw the owner again, wait: only adopt runs.
        hang = ("const getJSON = window.shell.getJSON; window.shell.getJSON = (p, ...a) => p.startsWith('/api/tasks')"
                " ? new Promise(() => {}) : getJSON.call(window.shell, p, ...a);")
        for name, step in (("filter press", "press('suggested'); await flush(); await flush();"),
                           ("today read", hang + " refresh(); await flush(); await flush(); await flush();")):
            with self.subTest(path=name):
                out = self.run_view(self.PICK.replace("ID", str(n)) + f" {step} R.after = ELS.details.html;",
                                    search="?show=open,external", answers=answers)
                self.assertIn("owner owner-b", out["R"]["details"])
                self.assertIn("owner owner-b", out["R"]["after"])

    def test_a_selected_row_that_holds_no_read_row_follows_the_next_tasks_reads(self):
        """sd:13977 lane review, class: the selected row held no row to compare, so a tasks read that moved its
        owner drew nothing. Each way it comes to hold none: the tasks read failed and the row left the lists,
        its Details read failed, All items went off and on, a count press hid its row. Each later sync draws.
        Review round 3, class: that draw ran before the row's command object was put again, so a row back on
        the lists drew as retired: fields off, no action. Each draw keeps the fields on and the first draw's bar."""
        from sd_dashboard import tasks_screen
        made, answers = self.external_answers()
        n, synced = made["Jira one"], {}
        details = [200, tasks_screen.details(self.connection, n, now=NOW)]
        for owner in ("owner-b", "owner-c"):
            self.connection.execute("UPDATE shadow SET assignee = ? WHERE url LIKE '%/ABC-1'", (owner,))
            synced[owner] = tasks_screen.document(self.connection, now=NOW)
        again = " press('open'); await flush(); await flush(); await flush();"
        back = f" QDOCS['/api/tasks'] = [200, {json.dumps(synced['owner-b'])}];{again} R.back = ELS.details.html;"
        for name, read, lost in (
                ("tasks read failed", details, self.tick({"error": "down"}, "lost", 500) + self.tick(synced["owner-b"], "back")),
                ("Details read failed", [500, {"error": "down"}], self.tick(synced["owner-b"], "back")),
                ("All items off, then on", details, again + back),
                ("a count press, then All items on", details, self.COUNT + " count('parked'); await flush(); await flush();" + back)):
            with self.subTest(path=name):
                out = self.run_view(BAR + self.PICK.replace("ID", str(n)) + lost + self.tick(synced["owner-c"], "next"),
                                    search="?show=open,external", answers={**answers, f"/api/tasks/{n}": read}, before=self.TICKS)
                acts = re.findall(r'data-cmd="([^"]+)"', out["R"]["details"])
                self.assertTrue(acts, "the first draw has its actions")
                for key, owner in (("details", "owner-a"), ("back", "owner-b"), ("next", "owner-c")):
                    self.assertIn(f"owner {owner}", out["R"][key])
                    self.assertNotIn("The fields are off", out["R"][key], key)
                    self.assertEqual(re.findall(r'data-cmd="([^"]+)"', out["R"][key]), acts, key)

    def test_a_row_back_on_the_lists_draws_its_notes_live_after_a_details_read_that_answered_off_them(self):
        """sd:13977 review round 3, class: the draw of a row back on the lists read command objects still
        retired. A Details read that answers while All items is off retires the notes' objects (putAll, the
        row's object is retired then); back on, the row and its notes are put live before the draw."""
        from sd_dashboard import tasks_screen
        made, answers = self.external_answers()
        n = made["Jira one"]
        note = self.note(n, "Check the owner first")
        answers["/api/tasks"] = [200, tasks_screen.document(self.connection, now=NOW)]
        answers[f"/api/tasks/{n}"] = [200, tasks_screen.details(self.connection, n, now=NOW)]
        pick = self.PICK.replace("ID", str(n))
        hold = (f"const getJSON = window.shell.getJSON; let answer; window.shell.getJSON = (p, ...a) => p === '/api/tasks/{n}'"
                " ? new Promise(ok => { answer = () => ok(getJSON.call(window.shell, p, ...a)); }) : getJSON.call(window.shell, p, ...a);")
        again = f" ELS.queue.listeners.click[0]({{ target: {{ closest: s => s === 'tr[data-id]' ? {{ dataset: {{ id: '{n}' }} }} : null }} }});"
        press = " press('open'); await flush(); await flush(); await flush();"
        out = self.run_view(f"{BAR}{pick} R.first = C.get('note:{note}').type; {hold}{again}{press} answer(); await flush();"
                            f" await flush(); R.off = [C.get('{n}').type, C.get('note:{note}').type];{press}"
                            f" R.on = [C.get('{n}').type, C.get('note:{note}').type]; R.back = ELS.details.html;",
                            search="?show=open,external", answers=answers)
        self.assertEqual(out["R"]["first"], "note")
        self.assertEqual(out["R"]["off"], ["not listed", "not listed"], "off the lists, neither runs a command")
        self.assertEqual(out["R"]["on"], ["item", "note"])
        self.assertIn(f'data-note="{note}"', out["R"]["back"])
        self.assertNotIn("The fields are off", out["R"]["back"])
        self.assertTrue(re.findall(r'data-cmd="([^"]+)"', out["R"]["back"]), "the Act bar is back")

    def test_a_suggested_rows_details_follow_each_revision_its_tasks_row_moves_to(self):
        """sd:13977 lane review, class: no Details read follows a suggested row's new revision (TD.adopt reads
        All items', Parked's and Advisories' rows), so its kept row was dropped at the first one and the
        second drew nothing."""
        from sd_dashboard import tasks_screen
        item, answers = self.suggested()
        answers["/api/tasks"], moved = [200, tasks_screen.document(self.connection, now=NOW)], []
        for title in ("Title two", "Title three"):
            self.connection.execute("UPDATE item SET title = ? WHERE id = ?", (title, item))
            moved.append(tasks_screen.document(self.connection, now=NOW))
        revisions = [{r["id"]: r for r in doc["rows"]}[item]["revision"] for doc in (answers["/api/tasks"][1], *moved)]
        self.assertEqual(len(set(revisions)), 3, "each title is another revision")
        out = self.run_view(self.PICK.replace("ID", str(item)) + self.tick(moved[0], "one") + self.tick(moved[1], "two")
                            + " R.reads = OUT.gets.filter(p => p.startsWith('/api/tasks/')).length;",
                            search="?show=suggested", answers=answers, before=self.TICKS)
        self.assertEqual(out["R"]["reads"], 1, "no Details read follows the tasks reads")
        self.assertIn("<h2>Ship the pickup</h2>", out["R"]["details"])
        self.assertIn("<h2>Title two</h2>", out["R"]["one"])
        self.assertIn("<h2>Title three</h2>", out["R"]["two"])

    def test_a_pull_request_task_is_no_external_issue_row(self):
        """sd:13784 re-review: GitHub Merge files a pull request's task under github:owner/repo#N, the form an
        issue's ref has (pr_merge.py); a failed enqueue leaves it open. Its shadow row is kind pull, so it is no
        issue: no `external`, and its row shows with External off. A ref an issue row names too stays an issue,
        unknown; a ref no shadow row names stays an issue, unknown (ruling #127200)."""
        from sd_dashboard import tasks_screen
        made, _ = self.external_answers()
        for title, number, kinds in (("Merge PR", 8, ("pull",)), ("Both kinds", 9, ("pull", "issue"))):
            made[title] = self.item(title, kind="task", priority=3, repo=str(self.checkout))
            self.connection.execute("UPDATE item SET source = 'task-ref', external_id = ? WHERE id = ?",
                                    (f"github:example/widget#{number}", made[title]))
            for kind in kinds:
                self.connection.execute(
                    "INSERT INTO shadow (tracker, repo, url, number, kind, author, assignee, first_seen, last_seen)"
                    " VALUES ('github', 'example/widget', ?, ?, ?, 'author-p', 'owner-p', ?, ?)",
                    (f"https://github.com/example/widget/{'pull' if kind == 'pull' else 'issues'}/{number}", number,
                     kind, NOW, NOW))
        document = tasks_screen.document(self.connection, now=NOW)
        rows = {r["id"]: r for r in document["rows"]}
        self.assertIsNone(rows[made["Merge PR"]]["external"])
        self.assertIsNone(tasks_screen.details(self.connection, made["Merge PR"], now=NOW)["row"]["external"])
        self.assertEqual(rows[made["Both kinds"]]["external"], {"by": "unknown", "owner": "unknown"})
        self.assertEqual(rows[made["GitHub one"]]["external"], {"by": "author-g", "owner": "owner-g"})
        out = self.run_view("open('system'); R.html = ELS.queue.html;", search="?show=open",
                            answers={"/api/tasks": [200, document]})
        self.assertIn(f'data-type="open" data-item="{made["Merge PR"]}"', out["R"]["html"])
        for title in ("Both kinds", "GitHub one"):
            self.assertNotIn(f'data-item="{made[title]}"', out["R"]["html"], title)

    def test_an_advisory_filed_after_the_now_read_stays_hidden_on_a_tasks_refresh(self):
        """sd:10915 lane review: the hidden set came from /api/now's ids alone, so an advisory item a refresh of
        /api/tasks brought in showed while the filter was off. The task row's own `advisory` flag hides it too."""
        from sd_dashboard import tasks_screen
        for title in ("Parked plain", "Parked advisory"):
            made = self.item(title, kind="task", priority=4, repo=str(self.checkout))
            self.connection.execute("UPDATE item SET status = 'parked', fields = json_set(COALESCE(fields, '{}'), '$.park', json_object('from', status, 'at', ?)) WHERE id = ?", (NOW, made))
            if title.endswith("advisory"):
                self.connection.execute("UPDATE item SET source = 'task-ref', external_id = ? WHERE id = ?",
                                        (f"advisory:sd:{made}", made))
        self.doc["advisories"] = {"key": "dashboard.queue_advisories", "ids": [], "row": None, "show": False, "error": ""}
        answers = {"/api/tasks": [200, tasks_screen.document(self.connection, now=NOW)]}
        out = self.run_view("R.tally = ELS['queue-tally'].html;", answers=answers, search="?show=parked")
        self.assertIn(">1 parked</a>", out["R"]["tally"])

    def test_each_repo_row_has_a_parked_box_first_that_shows_its_parked_tasks(self):
        """sd:9247 (operator 2026-11-17): "add a per repo tile for the respective parked items like the other tiles
        ... as last one, and have it do the same filtering". The box counts the repo's parked tasks the tally counts
        (no idea kind); its rows show only when it is pressed. Operator 2026-12-26 (sd:15983): "move parked to the left
        in the columns and filter", so the box now leads the row."""
        from sd_dashboard import tasks_screen
        for title, kind in (("Parked one", "task"), ("Parked two", "task"), ("Parked idea", "idea"), ("Still open", "task")):
            made = self.item(title, kind=kind, priority=4, repo=str(self.checkout))
            if title.startswith("Parked"):
                self.connection.execute("UPDATE item SET status = 'parked', fields = json_set(COALESCE(fields, '{}'), '$.park', json_object('from', status, 'at', ?)) WHERE id = ?", (NOW, made))
        answers = {"/api/tasks": [200, tasks_screen.document(self.connection, now=NOW)]}
        out = self.run_view(self.TILE + " open('system'); R.kids = kids(); R.html = ELS.queue.html;"
                            " tile('system', 'parked'); R.parked = kids(); R.tiled = ELS.queue.html;", answers=answers, search="?show=parked")
        extra, attrs, body = self.repo_detail(out["R"]["html"], "system")
        self.assertTrue(attrs.endswith(', 2 parked"'), attrs)
        boxes = re.findall(r'data-tile="(\w+)"', body)
        self.assertEqual(boxes[0], "parked", boxes)
        self.assertIn('title="2 · Parked: set aside by hand or by the nightly prune.">2</span>', body)
        self.assertEqual(out["R"]["kids"].count("parked"), 2, "sd:12211: Parked on shows its rows")
        self.assertEqual(out["R"]["parked"], ["parked", "parked"])
        self.assertIn("Parked one", out["R"]["tiled"])
        self.assertNotIn("Parked idea", out["R"]["tiled"])
        self.assertRegex(out["R"]["tiled"], rf'data-tile-clear="{re.escape(str(self.checkout))}">2 parked \(\d+ rows\) · Show all</button>')

    def test_a_parked_row_names_the_status_its_park_left_never_parked_twice(self):
        """sd:12744: since parked became a status, a Parked row read 'parked · parked'. It names the status the
        park left (`fields.park.from`); a park whose record does not read says 'parked' once."""
        from sd_dashboard import tasks_screen
        made = {}  # items 1 and 2: the fixture's lane entries take 3 on
        for title, held in (("No record", None), ("From ready", "ready")):
            made[title] = self.item(title, kind="task", priority=4, repo=str(self.checkout))
            if held:
                self.connection.execute("UPDATE item SET status = 'parked', fields = json_set(COALESCE(fields, '{}'), '$.park', json_object('from', ?, 'at', ?)) WHERE id = ?", (held, NOW, made[title]))
            else:
                self.connection.execute("UPDATE item SET status = 'parked', updated_at = ?, fields = json_set(COALESCE(fields, '{}'), '$.park', json_object('from', 'parked')) WHERE id = ?", (NOW, made[title]))
        answers = {"/api/tasks": [200, tasks_screen.document(self.connection, now=NOW)]}
        out = self.run_view(self.TILE + " open('system'); tile('system', 'parked'); R.tiled = ELS.queue.html;",
                            answers=answers, search="?show=parked")
        def detail(item):
            row = out["R"]["tiled"].split(f'data-type="parked" data-item="{item}"')[1].split("</tr>")[0]
            return row.split('<td class="detail">')[1].split("</td>")[0]
        self.assertTrue(detail(made["From ready"]).startswith("parked · ready · P4"), detail(made["From ready"]))
        self.assertTrue(detail(made["No record"]).startswith("parked · P4"), detail(made["No record"]))
        for item in made.values():
            self.assertNotIn("parked · parked", detail(item))

    def test_each_box_has_a_visible_label_and_an_accessible_name_in_box_order(self):
        """sd:9315: seven boxes sat under one 'Detail' head; the head now names each, in the order they draw."""
        self.doc["advisories"]["show"] = True  # sd:12211: every box counts
        out = self.run_view("R.html = ELS.queue.html;", search="?show=suggested,parked")
        _, _, body = self.repo_detail(out["R"]["html"], "system")
        boxes = re.findall(r'data-tile="(\w+)"', body)
        self.assertEqual(len(boxes), 9, boxes)
        names = re.findall(r'data-tile="(\w+)"[^>]*aria-label="Only the \d+ (\w+) rows"', body)
        self.assertEqual([b for b, _ in names], boxes, "a box has no accessible name")
        self.assertTrue(all(b == n for b, n in names), names)
        head = re.search(r'<table class="ledger active queue".*?<thead>(.*?)</thead>',
                         (v2.HERE / "today.html").read_text(encoding="utf-8"), re.S).group(1)
        keys = re.search(r'<span class="keys"[^>]*>(.*?)</span></th>', head, re.S)
        self.assertIsNotNone(keys, "the Detail head shows no box labels")
        self.assertEqual([means.split(":")[0].lower() for means in re.findall(r'<abbr title="([^"]*)">', keys.group(1))], boxes)

    # Operator 2026-12-26, sd:15983: Parked leads the boxes.
    FLOW = (("parked", "prk", "Parked: set aside by hand or by the nightly prune."),
            ("suggested", "sug", "Suggested: ready, due or planned, with no build yet."),
            ("working", "wrk", "Working: a build queued for a builder slot, a live session or a lane gate."),
            ("building", "bld", "Building: a builder is writing the code now."),
            ("next", "nxt", "Next: built and lead-reviewed, queued in the lane, waiting its turn."),
            ("review", "rev", "Review: the lane's merge review and gate run on the pull request."),
            ("merging", "mrg", "Merging: the lane runner claimed it and is merging it into main."),
            ("blocked", "blk", "Blocked: a failed build or review, or a wait on another item."),
            ("advisory", "adv", "Advisory: a review advisory filed for a later fix."))

    def test_the_boxes_head_and_help_read_as_work_moves_each_label_explained(self):
        """sd:15969 (operator 2026-12-26): the boxes read left to right as work moves; each Detail head label explains its
        box on hover and to a screen reader, in the box's own title's words, and Help lists the same lines."""
        self.doc["advisories"]["show"] = True
        out = self.run_view("R.html = ELS.queue.html;", search="?show=suggested,parked")
        _, _, body = self.repo_detail(out["R"]["html"], "system")
        self.assertEqual(re.findall(r'data-tile="(\w+)"', body), [box for box, _, _ in self.FLOW])
        titles = re.findall(r'<span class="pip[^"]*" title="([^"]*)">', body)
        head = (v2.HERE / "today.html").read_text(encoding="utf-8")
        keys = re.search(r'<span class="keys">(.*?)</span></th>', head, re.S)
        assert keys is not None, "the head labels are hidden from screen readers"
        abbrs = re.findall(r'<abbr title="([^"]*)">(\w+)<span class="sr"> ([^<]*)</span></abbr>', keys.group(1))
        self.assertEqual([(label, means) for _, label, means in self.FLOW], [(a[1], a[0]) for a in abbrs])
        self.assertEqual([a[0] for a in abbrs], [a[2] for a in abbrs], "hover and screen reader differ")
        for (_, _, means), title in zip(self.FLOW, titles, strict=True):
            self.assertRegex(unescape(title), rf"^\d+ · {re.escape(means)}")
        help_md = (v2.HERE / "help.md").read_text(encoding="utf-8")
        self.assertIn("\n".join(f"  - `{label}` {means}" for _, label, means in self.FLOW), help_md)

    def test_the_box_labels_are_as_narrow_as_the_boxes_and_sit_over_them(self):
        """pack sd:9569: the labels ran wider than the seven boxes under them, sat over no box and squeezed What."""
        head = (v2.HERE / "today.html").read_text(encoding="utf-8")
        keys = re.search(r'<span class="keys"[^>]*>(.*?)</span></th>', head, re.S).group(1)
        shown = re.findall(r'<abbr title="[^"]*">([^<]*)<span class="sr">', keys)
        self.assertEqual(len(shown), 9, keys)
        self.assertTrue(all(len(label) <= 3 for label in shown), shown)
        self.assertNotRegex(keys, r">\s+<", "a space between two labels moves every later label off its box")
        css = (v2.HERE / "static" / "today.css").read_text(encoding="utf-8")

        def rule(selector):
            found = re.search(r"^" + re.escape(selector) + r" \{([^}]*)\}", css, re.M)
            self.assertIsNotNone(found, f"today.css has no {selector} rule")
            return dict(re.findall(r"([\w-]+):\s*([^;]+);", found.group(1)))

        label, box = rule(".queue .keys > abbr"), rule(".queue .pip")
        self.assertEqual((label.get("width"), box.get("width")), ("var(--q-tile)", "var(--q-tile)"))
        self.assertEqual(label.get("margin-right"), box.get("margin-right"))
        self.assertNotIn("min-width", box, "a box that grows with its count leaves its label behind")

    def test_on_touch_the_labels_widen_with_the_boxes(self):
        """pack sd:9654: on touch, shell.css widens each td button to --row-touch; the 2.25rem labels fell behind."""
        shell = (v2.HERE / "static" / "shell.css").read_text(encoding="utf-8")
        self.assertRegex(shell, r"td > button:not\([^)]*\)[^{]*\{[^}]*min-width: var\(--row-touch\)",
                         "the touch rule this test guards against changed; recheck the queue boxes")
        css = (v2.HERE / "static" / "today.css").read_text(encoding="utf-8")
        coarse = re.search(r"@media \(pointer: coarse\) \{\s*\.queue \{([^}]*)\}", css)
        self.assertIsNotNone(coarse, "on touch each box is 2.75rem wide and its label stays 2.25rem")
        self.assertIn("--q-tile: var(--row-touch);", coarse.group(1))

    def parked_answers(self, repo):
        from sd_dashboard import tasks_screen
        if repo != self.checkout:
            upsert_repo(self.connection, str(repo), remote=f"https://github.com/example/{repo.name}.git", managed=1)
        made = self.item("Set aside", kind="task", priority=4, repo=str(repo))
        self.connection.execute("UPDATE item SET status = 'parked', fields = json_set(COALESCE(fields, '{}'), '$.park', json_object('from', status, 'at', ?)) WHERE id = ?", (NOW, made))
        return made, {"/api/tasks": [200, tasks_screen.document(self.connection, now=NOW)],
                      f"/api/tasks/{made}": [200, tasks_screen.details(self.connection, made, now=NOW)]}

    def test_parked_is_a_filter_and_each_of_the_three_boxes_follows_its_filter(self):
        """sd:12211 (operator 2026-12-04): a Parked filter shows each repo's parked rows; the
        suggested and advisory boxes count only while their filter is on, and say off otherwise; parked's goes."""
        made, answers = self.parked_answers(self.checkout)
        self.doc["advisories"] = {"key": "dashboard.queue_advisories", "ids": [], "row": None, "show": False, "error": ""}
        out = self.run_view("open('system'); R.kids = kids(); R.html = ELS.queue.html; R.filters = ELS['queue-filters'].html;"
                            " press('parked'); R.after = kids(); R.html2 = ELS.queue.html;", answers=answers)
        order = re.findall(r'data-f="qshow" data-v="(\w+)"', out["R"]["filters"])
        self.assertEqual(order, ["open", "parked", "suggested", "ended", "advisory", "external"])
        self.assertIn('Parked <span class="n">1</span></button>', out["R"]["filters"])
        self.assertNotIn("parked", out["R"]["kids"])
        _, attrs, body = self.repo_detail(out["R"]["html"], "system")
        self.assertTrue(attrs.endswith(', 1 blocked, advisory off, parked off"'), attrs)
        self.assertIn('"suggested off, ', attrs)
        # sd:15299, sd:15386 (operator 2026-12-21): a Show filter that is off hides its column, box and head label.
        for box in ("suggested", "advisory", "parked"):
            self.assertNotIn(f'data-tile="{box}"', out["R"]["html"])
        self.assertEqual(re.findall(r'data-tile="(\w+)"', out["R"]["html2"])[0], "parked")
        self.assertEqual(out["R"]["after"].count("parked"), 1)
        self.assertEqual(out["urls"][-1], {"show": "parked"})
        _, attrs, body = self.repo_detail(out["R"]["html2"], "system")
        self.assertTrue(attrs.endswith(', 1 blocked, advisory off, 1 parked"'), attrs)
        self.assertIn('"suggested off, ', attrs)
        self.assertIn('title="1 · Parked: set aside by hand or by the nightly prune.">1</span>', body)
        kept = self.run_view("open('system'); R.kids = kids();", search="?show=parked", answers=answers)
        self.assertEqual(kept["R"]["kids"].count("parked"), 1)

    def test_an_off_filters_head_label_is_hidden_by_a_rule_nothing_outranks(self):
        """sd:15328: the test read the hiding rule's text, so the rule commented out, or outranked by a later
        `display` on the label, still passed. Its selectors are read from the page's stylesheets with comments
        removed, and no other `display` on an `abbr` in them may win the cascade over it."""
        page = page_rules()
        for box, title in (("advisory", "Advisory:"), ("suggested", "Suggested:"), ("parked", "Parked:")):
            with self.subTest(box):
                hide = f'.queue:not(:has([data-tile="{box}"])) .keys > abbr[title^="{title}"]'
                hiding = [(at, sel) for at, sel, body in page if sel == hide and DISPLAY.findall(body) == ["none"]]
                self.assertTrue(hiding, f"no stylesheet of the page hides {hide}")
                at, rank = hiding[-1][0], specificity(hide)
                for later, sel, body in page:
                    if re.search(r"\babbr\b[^\s>+~]*$", sel) and DISPLAY.search(body) and sel != hide:
                        self.assertNotIn("!important", body, sel)
                        wins = (specificity(sel), later) > (rank, at)
                        self.assertFalse(wins and "none" not in DISPLAY.findall(body), f"{sel} outranks {hide}")

    def test_a_press_on_a_filters_count_shows_that_type_alone(self):
        """sd:12211 (operator note #108870): a press on Parked's count shows only parked rows and turns the other
        Show filters off; a press on a filter's label after it shows every type again."""
        made, answers = self.parked_answers(self.checkout)
        count = ("const count = v => ELS['queue-filters'].listeners.click[0]({ target: { closest: s =>"
                 " s === 'button[data-f=\"qshow\"]' ? { dataset: { v } } : s === '.n' ? {} : null } });")
        out = self.run_view(count + " count('parked'); open('system'); R.only = kids(); R.filters = ELS['queue-filters'].html;"
                            " press('ended'); R.after = kids();", search="?show=suggested", answers=answers)
        self.assertEqual(out["R"]["only"], ["parked"])
        self.assertIn('data-v="parked" aria-pressed="true"', out["R"]["filters"])
        self.assertIn('data-v="suggested" aria-pressed="false"', out["R"]["filters"])
        self.assertEqual(out["urls"][0], {"show": "parked"})
        self.assertIn("working", out["R"]["after"])
        self.assertIn("parked", out["R"]["after"])

    def test_a_press_on_a_count_releases_a_pressed_tile(self):
        """Lead review of sd:12211: a Working tile pressed before a press on Parked's count kept showing Working rows
        and hid the Parked rows the count selects; the count press releases the tile."""
        made, answers = self.parked_answers(self.checkout)
        count = ("const count = v => ELS['queue-filters'].listeners.click[0]({ target: { closest: s =>"
                 " s === 'button[data-f=\"qshow\"]' ? { dataset: { v } } : s === '.n' ? {} : null } });")
        out = self.run_view(self.TILE + " " + count + " open('system'); tile('system', 'working'); count('parked');"
                            " R.only = kids();", search="?show=parked", answers=answers)
        self.assertEqual(out["R"]["only"], ["parked"])

    def test_a_tile_pressed_after_a_count_keeps_to_the_counts_type(self):
        """sd:12382: a Working tile pressed after a press on Parked's count showed Working rows, so the tile
        overrode the count's one-type view; the tile now shows only its rows of that type."""
        made, answers = self.parked_answers(self.checkout)
        count = ("const count = v => ELS['queue-filters'].listeners.click[0]({ target: { closest: s =>"
                 " s === 'button[data-f=\"qshow\"]' ? { dataset: { v } } : s === '.n' ? {} : null } });")
        out = self.run_view(self.TILE + " " + count + " open('system'); count('parked'); tile('system', 'working');"
                            " R.only = kids(); tile('system', 'parked'); R.parked = kids();",
                            search="?show=parked", answers=answers)
        self.assertEqual(out["R"]["only"], [])
        self.assertEqual(out["R"]["parked"], ["parked"])

    def test_a_count_press_never_writes_the_advisories_setting(self):
        """Lane review of sd:12211, class: a view-local filter press that writes the fleet-wide Advisories row.
        Instances: another filter's count with the row on; Advisories' count with the row off; a label press
        that only ends a count's view. Each shows or hides advisory rows in this view alone."""
        from sd_dashboard import tasks_screen
        made = self.item("Lane advisory", kind="task", priority=4, repo=str(self.checkout))
        self.connection.execute("UPDATE item SET source = 'task-ref', external_id = ? WHERE id = ?",
                                (f"advisory:sd:{made}", made))
        count = ("const count = v => ELS['queue-filters'].listeners.click[0]({ target: { closest: s =>"
                 " s === 'button[data-f=\"qshow\"]' ? { dataset: { v } } : s === '.n' ? {} : null } });")
        for show, script, rows, pressed in (
                (True, "count('suggested');", "suggested", "false"),
                (False, "count('advisory');", "advisory", "true"),
                (True, "count('suggested'); press('advisory');", "advisory", "true")):
            with self.subTest(show=show, script=script):
                self.doc["advisories"] = {"key": "dashboard.queue_advisories", "ids": [made],
                                          "row": "on" if show else None, "show": show, "error": ""}
                answers = {"/api/tasks": [200, tasks_screen.document(self.connection, now=NOW)]}
                out = self.run_view(count + " open('system'); " + script + " await flush(); R.kids = kids();"
                                    " R.filters = ELS['queue-filters'].html;", search="?show=suggested",
                                    answers=answers)
                self.assertEqual([p[0] for p in out["posts"] if p[0] == "/api/settings/row"], [])
                self.assertEqual("advisory" in out["R"]["kids"], rows == "advisory", out["R"]["kids"])
                self.assertIn(f'data-v="advisory" aria-pressed="{pressed}"', out["R"]["filters"])

    def test_a_press_on_suggesteds_count_turns_all_items_off(self):
        """sd:12211 (operator 2026-12-04): with All items on, a press on Suggested's count shows suggested rows
        alone; All items and Parked go off, so no other item shows."""
        made, answers = self.parked_answers(self.checkout)
        self.doc["queues"]["suggested"] = [{"id": 61, "repo": "~/repos/example/system", "title": "Next 61",
                                            "status": "ready", "why": "ready", "due": None, "priority": None}]
        count = ("const count = v => ELS['queue-filters'].listeners.click[0]({ target: { closest: s =>"
                 " s === 'button[data-f=\"qshow\"]' ? { dataset: { v } } : s === '.n' ? {} : null } });")
        out = self.run_view("open('system'); R.before = kids(); " + count + " count('suggested');"
                            " R.only = kids(); R.filters = ELS['queue-filters'].html;",
                            search="?show=suggested,open,parked", answers=answers)
        self.assertIn("parked", out["R"]["before"])
        self.assertEqual(set(out["R"]["only"]), {"suggested"})
        for v in ("open", "parked", "advisory"):
            self.assertIn(f'data-v="{v}" aria-pressed="false"', out["R"]["filters"])
        self.assertIn('data-v="suggested" aria-pressed="true"', out["R"]["filters"])
        self.assertEqual(out["urls"][-1], {"show": "suggested"})

    def test_a_parked_item_is_its_parked_row_alone_and_says_why_it_waits(self):
        """pack sd:9425: a parked item with a blocked build showed under Blocked and under Parked (aura-research
        sd:6242). Neither its blocked build nor its failed lane entry is a row, Blocked counts neither, and the
        Parked row carries each one's reason."""
        built, _ = self.parked_answers(self.checkout)  # a blocked build, no lane entry
        made, answers = self.parked_answers(self.checkout)  # a failed lane entry
        self.list(self.entries() + [{"item": made, "title": "Set aside", "status": "failed", "step": "prepare",
                                     "reason": "gate failed", "finished_at": NOW}])
        asg = {"id": 90, "lead": 90, "item": built, "title": "Set aside", "repo": str(self.checkout),
               "why": "build run ended", "since": NOW, "retry": {"allowed": True, "reason": ""},
               "cancel": {"allowed": True, "reason": ""}}
        answers["/api/queue/runner"] = [200, {**self.RUNNER, "blocked": [asg]}]
        out = self.run_view(self.TILE + " open('system'); R.html = ELS.queue.html; tile('system', 'parked');"
                            " R.tiled = ELS.queue.html;", answers=answers, search="?show=parked")
        _, attrs, _ = self.repo_detail(out["R"]["html"], "system")
        self.assertIn(" 1 blocked,", attrs, "the fixture's skipped row, not the parked item's")
        self.assertNotIn('data-asg-row="90"', out["R"]["html"])
        self.assertNotIn(f'data-id="entry:{self.checkout}:{made}"', out["R"]["html"])
        def row(item):
            return out["R"]["tiled"].split(f'data-type="parked" data-item="{item}"')[1].split("</tr>")[0]
        self.assertIn("blocked build · build 90 · build run ended", row(built))
        self.assertIn("lane failed at prepare · gate failed", row(made))

    def test_external_off_keeps_a_parked_issue_items_blocked_rows_and_controls(self):
        """sd:13784 review, class: External dropped a listed row after other rows folded into it. A parked Jira or
        GitHub issue item takes its blocked build (instance: runner blocked) and its failed lane entry (instance:
        lane blocked) onto its Parked row; with External off (the default) that row went, and Retry, Cancel and
        Fix with it. Such a row stays; a parked issue item nothing folded into stays hidden."""
        from sd_dashboard import tasks_screen
        built, _ = self.parked_answers(self.checkout)
        made, answers = self.parked_answers(self.checkout)
        quiet, _ = self.parked_answers(self.checkout)
        for n, one in enumerate((built, made, quiet)):
            self.connection.execute("UPDATE item SET source = 'task-ref', external_id = ? WHERE id = ?",
                                    (f"jira:ABC-{n + 1}", one))
        answers["/api/tasks"] = [200, tasks_screen.document(self.connection, now=NOW)]
        self.list(self.entries() + [{"item": made, "title": "Set aside", "status": "failed", "step": "prepare",
                                     "reason": "gate failed", "finished_at": NOW}])
        asg = {"id": 90, "lead": 90, "item": built, "title": "Set aside", "repo": str(self.checkout),
               "why": "build run ended", "since": NOW, "retry": {"allowed": True, "reason": ""},
               "cancel": {"allowed": True, "reason": ""}}
        answers["/api/queue/runner"] = [200, {**self.RUNNER, "blocked": [asg]}]
        out = self.run_view("open('system'); R.html = ELS.queue.html;", answers=answers, search="?show=parked")
        html = out["R"]["html"]
        def row(item):
            parts = html.split(f'data-type="parked" data-item="{item}"')
            self.assertEqual(len(parts), 2, f"#{item} has one parked row")
            return parts[1].split("</tr>")[0]
        self.assertIn("blocked build · build 90 · build run ended", row(built))
        self.assertIn('aria-label="Retry build 90: queue its bundle again"', row(built))
        self.assertIn("lane failed at prepare · gate failed", row(made))
        self.assertIn("by unknown · owner unknown", row(made))
        self.assertNotIn(f'data-type="parked" data-item="{quiet}"', html)

    def test_a_hidden_advisory_parked_item_moves_none_of_its_rows_back_into_blocked(self):
        """sd:10915 review: hiding advisories dropped a parked item from the parked set too, so its blocked build and
        failed lane entry were Blocked rows again. Hidden, the item is no row at all and Blocked counts neither."""
        built, _ = self.parked_answers(self.checkout)
        made, answers = self.parked_answers(self.checkout)
        self.list(self.entries() + [{"item": made, "title": "Set aside", "status": "failed", "step": "prepare",
                                     "reason": "gate failed", "finished_at": NOW}])
        asg = {"id": 90, "lead": 90, "item": built, "title": "Set aside", "repo": str(self.checkout),
               "why": "build run ended", "since": NOW, "retry": {"allowed": True, "reason": ""},
               "cancel": {"allowed": True, "reason": ""}}
        answers["/api/queue/runner"] = [200, {**self.RUNNER, "blocked": [asg]}]
        self.doc["advisories"] = {"key": "dashboard.queue_advisories", "ids": [built, made], "row": None,
                                  "show": False, "error": ""}
        out = self.run_view("open('system'); R.html = ELS.queue.html;", answers=answers, search="?show=parked")
        _, attrs, _ = self.repo_detail(out["R"]["html"], "system")
        self.assertIn(" 1 blocked,", attrs, "the fixture's skipped row, not the hidden parked item's")
        self.assertIn(" 0 parked", attrs)
        self.assertNotIn('data-asg-row="90"', out["R"]["html"])
        self.assertNotIn(f'data-id="entry:{self.checkout}:{made}"', out["R"]["html"])

    def test_a_parked_items_blocked_rows_keep_their_controls_on_its_parked_row(self):
        """Re-review of pack sd:9425: the Parked row took the blocked rows' reasons and dropped their controls, so a
        parked item's failed lane entry or blocked build could not be retried, approved, fixed or cancelled."""
        built, _ = self.parked_answers(self.checkout)
        made, answers = self.parked_answers(self.checkout)
        self.list(self.entries() + [{"item": made, "title": "Set aside", "status": "failed", "step": "prepare",
                                     "reason": "gate failed", "finished_at": NOW}])
        asg = {"id": 90, "lead": 90, "item": built, "title": "Set aside", "repo": str(self.checkout),
               "why": "build run ended", "since": NOW, "retry": {"allowed": True, "reason": ""},
               "cancel": {"allowed": True, "reason": ""}}
        answers["/api/queue/runner"] = [200, {**self.RUNNER, "blocked": [asg]}]
        out = self.run_view(self.TILE + " C.rowActions = id => mk`<i data-acts=\"${id}\"></i>`; open('system');"
                            " tile('system', 'parked'); R.tiled = ELS.queue.html;", answers=answers, search="?show=parked")
        def row(item):
            return out["R"]["tiled"].split(f'data-type="parked" data-item="{item}"')[1].split("</tr>")[0]
        self.assertIn(f'data-act="retry" data-item="{made}" data-repo="{self.checkout}"', row(made))
        self.assertIn('data-asg="retry" data-id="90"', row(built))
        self.assertIn('data-asg="cancel" data-id="90"', row(built))
        # Re-review of sd:9425: the entry's own actions, its Details among them, stay with it.
        self.assertIn(f'data-acts="entry:{self.checkout}:{made}"', row(made))

    def test_a_parked_items_failed_entry_opens_its_lane_entry_details_from_the_parked_row(self):
        """sd:9657: a click on the Parked row selects the task, and the entry's menu holds no command that opens
        Lane entry Details, so the parked row keeps a Details button that selects the entry."""
        made, answers = self.parked_answers(self.checkout)
        self.list(self.entries() + [{"item": made, "title": "Set aside", "status": "failed", "step": "prepare",
                                     "reason": "gate failed", "finished_at": NOW}])
        entry = f"entry:{self.checkout}:{made}"
        out = self.run_view(self.TILE + " open('system'); tile('system', 'parked'); R.tiled = ELS.queue.html;"
                            " act('button[data-entry]', { entry: " + json.dumps(entry) + " });"
                            " R.details = ELS.details.html; R.row = location.search;", answers=answers,
                            search="?show=suggested,parked")
        row = out["R"]["tiled"].split(f'data-type="parked" data-item="{made}"')[1].split("</tr>")[0]
        self.assertIn(f'data-entry="{entry}"', row)
        self.assertIn("Lane entry · blocked", out["R"]["details"])
        self.assertIn(f"#{made} Set aside", out["R"]["details"])

    def test_a_repo_whose_only_rows_are_parked_still_shows_its_parked_box(self):
        """Review of sd:9247: a repo with nothing but parked tasks drew no row, so its box was unreachable."""
        solo = self.checkout.parent / "solo"
        made, answers = self.parked_answers(solo)
        out = self.run_view(self.TILE + " R.repos = repos(); tile('solo', 'parked'); R.kids = kids();", answers=answers, search="?show=parked")
        self.assertIn("solo:false", out["R"]["repos"])
        self.assertEqual(out["R"]["kids"], ["parked"])

    # sd:9258: review round 4 of sd:9247, four advisories.
    def test_two_checkouts_with_one_name_each_get_their_own_parked_box(self):
        self.parked_answers(self.checkout)
        twin = self.checkout.parent / "elsewhere" / self.checkout.name
        _, answers = self.parked_answers(twin)
        out = self.run_view("R.html = ELS.queue.html; R.keys = keys();", answers=answers, search="?show=parked")
        keys = out["R"]["keys"]
        for path in (self.checkout, twin):
            self.assertIn(str(path), keys)
            self.assertIn('title="1 · Parked:', self.repo_detail(out["R"]["html"], re.escape(str(path)))[2], path)

    def test_suggested_caps_each_checkout_not_each_name_before_queue_reads(self):
        # Lane review of sd:9258: Suggested capped by folder name at the Today read, before Queue's reads split two
        # checkouts of one name, so nine for one hid the other's only suggestion.
        twin = self.checkout.parent / "elsewhere" / self.checkout.name
        _, answers = self.parked_answers(twin)
        def row(n, repo):
            return {"id": n, "repo": str(repo), "title": f"Next {n}", "status": "ready", "why": "ready", "due": None,
                    "priority": 2}
        self.doc["queues"]["suggested"] = [row(n, self.checkout) for n in range(60, 69)] + [row(99, twin)]
        out = self.run_view(f"open({json.dumps(str(twin))}); R.twin = kids(); open({json.dumps(str(self.checkout))});"
                            " R.here = kids();", search="?show=suggested", answers=answers)
        self.assertEqual(out["R"]["twin"].count("suggested"), 1, "the twin's one suggestion was capped away")
        self.assertEqual(out["R"]["here"].count("suggested"), 9)

    # sd:9258 round 2: each place that keyed a repo by a name made from its path keys it by the repo row's path.
    HOMES = (Path("/Users/operator/repos/demo"), Path("/home/operator/repos/demo"))

    def homes(self):
        for home in self.HOMES:
            _, answers = self.parked_answers(home)
        return answers

    def test_two_homes_of_one_path_each_get_their_own_row_and_parked_box(self):
        out = self.run_view("R.html = ELS.queue.html; R.keys = keys();", answers=self.homes(), search="?show=parked")
        for home in self.HOMES:
            self.assertIn(str(home), out["R"]["keys"])
            self.assertIn('title="1 · Parked:', self.repo_detail(out["R"]["html"], re.escape(str(home)))[2], home)

    def test_a_lane_not_read_marks_only_its_own_repository(self):
        answers = self.homes()
        doc = queue_screen.document(self.connection, now=NOW)
        doc["problems"] = [p for p in doc["problems"] if p["key"] == str(self.HOMES[0])]
        answers["/api/queue"] = [200, doc]
        out = self.run_view("R.html = ELS.queue.html;", answers=answers, search="?show=parked")
        self.assertIn("lane not read", self.repo_detail(out["R"]["html"], re.escape(str(self.HOMES[0])))[2])
        self.assertNotIn("lane not read", self.repo_detail(out["R"]["html"], re.escape(str(self.HOMES[1])))[2])

    def test_suggested_caps_each_repository_key_not_its_home_relative_path(self):
        answers = self.homes()
        def row(n, repo):
            return {"id": n, "repo": str(repo), "title": f"Next {n}", "status": "ready", "why": "ready", "due": None,
                    "priority": 2}
        self.doc["queues"]["suggested"] = [row(n, self.HOMES[0]) for n in range(60, 69)] + [row(99, self.HOMES[1])]
        out = self.run_view(f"open({json.dumps(str(self.HOMES[1]))}); R.twin = kids();", search="?show=suggested",
                            answers=answers)
        self.assertEqual(out["R"]["twin"].count("suggested"), 1, "the twin's one suggestion was capped away")

    def test_a_lane_groups_by_its_repository_key_not_its_checkout_path(self):
        # The checkout is this machine's path; the live item names the repo row's path, as every item read does.
        _, answers = self.parked_answers(Path("~/example.test/twin/system"))
        doc = queue_screen.document(self.connection, now=NOW)
        doc["lanes"][0]["key"] = "~/example.test/system"
        answers["/api/queue"] = [200, doc]
        self.doc["active"]["rows"] = [{**self.LIVE, "repo": "~/example.test/system"}]
        out = self.run_view("open('~/example.test/system'); R.keys = keys(); R.kids = kids();", answers=answers)
        self.assertNotIn(str(self.checkout), out["R"]["keys"])
        self.assertIn("working", out["R"]["kids"])
        self.assertIn("merging", out["R"]["kids"])

    def test_a_shared_folder_name_shows_each_key_and_a_lone_one_its_name(self):
        out = self.run_view("R.repos = repos();", answers=self.homes(), search="?show=parked")
        self.assertIn(f"{self.HOMES[0]}:false", out["R"]["repos"])
        self.assertIn(f"{self.HOMES[1]}:false", out["R"]["repos"])
        self.assertIn("system:false", out["R"]["repos"])

    def test_a_parked_task_with_no_repo_is_neither_counted_nor_adopted(self):
        """sd:14284: no box holds it, so the tally, which adds up the boxes, counts it no more."""
        from sd_dashboard import tasks_screen
        made = self.item("Loose", kind="task", priority=4)
        self.connection.execute("UPDATE item SET status = 'parked', fields = json_set(COALESCE(fields, '{}'), '$.park', json_object('from', status, 'at', ?)) WHERE id = ?", (NOW, made))
        answers = {"/api/tasks": [200, tasks_screen.document(self.connection, now=NOW)]}
        out = self.run_view(f"R.tally = ELS['queue-tally'].html; R.adopted = OBJ.has('{made}');", answers=answers)
        self.assertNotIn("parked", out["R"]["tally"])
        self.assertFalse(out["R"]["adopted"], "a parked task with no repo has no row, so no row object")

    def test_a_failed_tasks_read_leaves_the_parked_box_unknown_not_zero(self):
        out = self.run_view("R.html = ELS.queue.html;", answers={"/api/tasks": [502, {"error": "down"}]}, search="?show=parked")
        _, attrs, body = self.repo_detail(out["R"]["html"], "system")
        self.assertTrue(attrs.endswith(', parked not read"'), attrs)
        self.assertNotIn('title="0 · Parked', body)
        self.assertRegex(body, r'data-tile="parked"[^>]* disabled><span class="pip" title="parked: tasks not read: down">▨</span>')

    def test_a_repo_whose_only_rows_are_parked_is_not_listed_with_parked_off(self):
        # sd:12211: beta's other row is a suggested one, hidden while Suggested is off (?show=); its parked row is
        # hidden while Parked is off, so beta has no row to show.
        made, answers = self.parked_answers(Path("~/repos/example/beta"))
        out = self.run_view("R.repos = repos();", answers=answers)
        self.assertNotIn("beta:false", out["R"]["repos"])

    def test_a_parked_row_has_its_actions_and_its_details(self):
        """Review of sd:9247: a parked row was never adopted, so its Act cell was blank and Details found nothing."""
        made, answers = self.parked_answers(self.checkout)
        out = self.run_view(self.TILE + " C.rowActions = id => mk`<i data-acts=\"${id}\"></i>`; tile('system', 'parked');"
                            " R.html = ELS.queue.html;"
                            f" ELS.queue.listeners.click[0]({{ target: {{ closest: s => s === 'tr[data-id]' ? {{ dataset: {{ id: '{made}' }} }} : null }} }});"
                            " await flush(); await flush(); R.details = ELS.details.html;", answers=answers, search="?show=parked")
        self.assertIn(f'<i data-acts="{made}"></i>', out["R"]["html"])
        self.assertIn('id="det-title" class="fld" value="Set aside"', out["R"]["details"])

    # Review round 2 of sd:9247, class: parked rows drawn or reached unlike the other rows.
    def test_a_repo_whose_lane_was_not_read_still_offers_its_parked_box(self):
        made, answers = self.parked_answers(self.checkout)
        answers["/api/queue"] = [502, {"error": "down"}]
        out = self.run_view(self.TILE + " R.html = ELS.queue.html; tile('system', 'parked'); R.kids = kids();", answers=answers, search="?show=parked")
        cell = self.repo_detail(out["R"]["html"], "system")[2]
        self.assertIn("lane not read", cell)
        self.assertIn('data-tile="parked"', cell)
        self.assertEqual(out["R"]["kids"], ["parked"])

    def test_a_parked_task_with_an_open_pr_is_its_pr_row_alone(self):
        # sd:12787 (operator 2026-12-06): one row per item, in the box of its current state: the PR wait.
        made, answers = self.parked_answers(self.checkout)
        lanes = queue_screen.document(self.connection, now=NOW)
        answers["/api/queue"] = [200, lanes]
        lanes["prs"] = {"error": "", "rows": [
            {"item": made, "title": "Waits", "repo": str(self.checkout), "url": "https://github.com/example/system/pull/9",
             "lane": "awaiting_you", "on": "you", "since": "2026-09-06T11:00:00+00:00", "waited": 3600}]}
        out = self.run_view(self.TILE + " R.html = ELS.queue.html; tile('system', 'parked'); R.kids = kids();"
                            " tile('system', 'review'); R.review = ELS.queue.html;", answers=answers, search="?show=parked")
        self.assertNotIn("parked", out["R"]["kids"])
        self.assertIn(" 0 parked", self.repo_detail(out["R"]["html"], "system")[1])
        self.assertIn(f'data-pr="{made}"', out["R"]["review"])

    def test_riders_fold_under_their_pr_row_and_an_item_with_no_pr_keeps_its_row(self):
        """sd:12922 (operator 2026-12-07): the Queue drew a PR's lead and each item riding it as rows of their own,
        and read as one PR per row. One PR row names its riders; an item that rides no PR keeps its own row."""
        from sd_dashboard import tasks_screen
        from sd_db.writes import transition
        repo = str(self.checkout)
        while self.item("Filler, no repo") < 100:  # past the lane fixture's item numbers, which its entries take
            pass
        lead = self.item("Lead of the PR", kind="task", priority=2, repo=repo, status="in_progress")
        riders = [self.item(f"Rider {n}", kind="task", priority=2, repo=repo, status="in_progress") for n in range(3)]
        for rider in riders:
            transition(self.connection, rider, "blocked", who="operator", reason=f"rides draft #60 (sd:{lead}); fixed")
        alone = self.item("Blocked on its own", kind="task", priority=2, repo=repo, status="in_progress")
        transition(self.connection, alone, "blocked", who="operator", reason="Waits on the vendor")
        lanes = queue_screen.document(self.connection, now=NOW)
        lanes["prs"] = {"error": "", "rows": [
            {"item": lead, "title": "Lead of the PR", "repo": repo, "url": "https://github.com/example/system/pull/60",
             "lane": "awaiting_them", "on": "reviewers", "since": NOW, "waited": 60}]}
        view = "open('system'); R.html = ELS.queue.html; R.filters = ELS['queue-filters'].html;"
        out = self.run_view(view, search="?show=open", answers={
            "/api/queue": [200, lanes], "/api/tasks": [200, tasks_screen.document(self.connection, now=NOW)]})
        # All items counts the one item no other row holds: the riders fold, as the lead's PR row takes the lead.
        self.assertIn('All items <span class="n">1</span>', out["R"]["filters"])
        rows = out["R"]["html"].split('<tr class="child"')[1:]
        mine = [tr for tr in rows if any(f"#{n} " in tr for n in (lead, *riders))]
        self.assertEqual(len(mine), 1, mine)
        self.assertIn(f'data-pr="{lead}"', mine[0])
        self.assertIn("3 riders on #60", mine[0])
        for rider in riders:
            self.assertIn(f"#{rider} Rider", mine[0])
        self.assertEqual(len([tr for tr in rows if f"#{alone} Blocked on its own" in tr]), 1)
        # A rider whose lead has no row (its PR merged, the lead done) keeps its own row.
        from sd_db import workflow
        workflow.change_status(self.connection, lead, "done", who="test", reason="merged")
        lanes["prs"] = {"error": "", "rows": []}
        out = self.run_view(view, search="?show=open", answers={
            "/api/queue": [200, lanes], "/api/tasks": [200, tasks_screen.document(self.connection, now=NOW)]})
        rows = out["R"]["html"].split('<tr class="child"')[1:]
        for rider in riders:
            self.assertEqual(len([tr for tr in rows if f'data-item="{rider}"' in tr]), 1, rider)

    # sd:12922 review, class: the fold follows how the lead's row is drawn (a filter, a hidden box, its click), not
    # the rider's own state. Instances: the All items count with the filter off, a lead whose only row a filter or
    # box hides, and a click on a rider's link in the lead's row.
    def rider_answers(self, lead_status="in_progress", pr=True):
        from sd_dashboard import tasks_screen
        from sd_db.writes import transition
        repo = str(self.checkout)
        while self.item("Filler, no repo") < 100:  # past the lane fixture's item numbers, which its entries take
            pass
        lead = self.item("Lead of the PR", kind="task", priority=2, repo=repo, status="in_progress")
        if lead_status == "parked":
            self.connection.execute("UPDATE item SET status = 'parked', fields = json_set(COALESCE(fields, '{}'), "
                                    "'$.park', json_object('from', status, 'at', ?)) WHERE id = ?", (NOW, lead))
        riders = [self.item(f"Rider {n}", kind="task", priority=2, repo=repo, status="in_progress") for n in range(2)]
        for rider in riders:
            transition(self.connection, rider, "blocked", who="operator", reason=f"rides draft #60 (sd:{lead})")
        lanes = queue_screen.document(self.connection, now=NOW)
        lanes["prs"] = {"error": "", "rows": [
            {"item": lead, "title": "Lead of the PR", "repo": repo, "url": "https://github.com/example/system/pull/60",
             "lane": "awaiting_them", "on": "reviewers", "since": NOW, "waited": 60}] if pr else []}
        return lead, riders, {"/api/queue": [200, lanes],
                              "/api/tasks": [200, tasks_screen.document(self.connection, now=NOW)]}

    def test_the_all_items_count_leaves_out_folded_riders_with_the_filter_off_too(self):
        """sd:12922 review: with All items off no rider row was drawn, so none folded and the count held them; on, it
        did not. A filter must not move a count (pack sd:8127)."""
        _, _, answers = self.rider_answers()
        view = "R.filters = ELS['queue-filters'].html;"
        for search in ("?show=", "?show=open"):
            with self.subTest(search=search):
                out = self.run_view(view, search=search, answers=answers)
                self.assertIn('All items <span class="n">0</span>', out["R"]["filters"])

    def test_a_rider_keeps_its_row_when_its_leads_only_row_is_filtered_or_boxed(self):
        """sd:12922 review: a lead whose one row is an open, suggested, parked or advisory row, which a filter or a
        box hides, folded its riders out of sight. Such a lead folds nothing; its riders keep their own rows."""
        for status in ("in_progress", "parked"):
            with self.subTest(lead=status):
                self.setUp()
                lead, riders, answers = self.rider_answers(lead_status=status, pr=False)
                out = self.run_view(self.TILE + " open('system'); tile('system', 'parked'); R.parked = ELS.queue.html;"
                                    " tile('system', 'parked'); R.html = ELS.queue.html;", search="?show=open",
                                    answers=answers)
                rows = out["R"]["html"].split('<tr class="child"')[1:]
                for rider in riders:
                    self.assertEqual(len([tr for tr in rows if f'data-item="{rider}"' in tr]), 1, (status, rider))
                self.assertNotIn("riders on #60", out["R"]["html"] + out["R"]["parked"])

    def test_a_riders_read_that_failed_keeps_each_riders_row_and_is_said(self):
        """sd:12922 failure table: with no riders read, nothing folds, each rider keeps its row, and the note
        under the Queue says the read failed."""
        lead, riders, answers = self.rider_answers()
        answers["/api/queue"][1]["riders"] = {"rows": {}, "error": "riders were not read: OperationalError: locked"}
        out = self.run_view("open('system'); R.html = ELS.queue.html; R.note = ELS['queue-note'].textContent;",
                            search="?show=open", answers=answers)
        rows = out["R"]["html"].split('<tr class="child"')[1:]
        for rider in riders:
            self.assertEqual(len([tr for tr in rows if f'data-item="{rider}"' in tr]), 1, rider)
        self.assertNotIn("riders on #60", out["R"]["html"])
        self.assertIn("riders were not read: OperationalError: locked", out["R"]["note"])

    def test_a_lead_that_rides_another_pr_folds_none_of_its_riders(self):
        """sd:12922 failure table: a lead that itself rides another item's PR is no lead: were it folded away
        too, its riders would leave sight with it. Its riders keep their own rows."""
        from sd_db.writes import transition
        other = self.item("Other lead", kind="task", priority=2, repo=str(self.checkout), status="in_progress")
        lead, riders, answers = self.rider_answers()
        transition(self.connection, lead, "blocked", who="operator", reason=f"rides draft #61 (sd:{other})")
        answers["/api/queue"][1]["riders"] = queue_screen.rider_rows(self.connection)
        out = self.run_view("open('system'); R.html = ELS.queue.html;", search="?show=open", answers=answers)
        rows = out["R"]["html"].split('<tr class="child"')[1:]
        for rider in riders:
            self.assertEqual(len([tr for tr in rows if f'data-item="{rider}"' in tr]), 1, rider)
        self.assertNotIn("riders on #60", out["R"]["html"])

    # sd:12922 review round 3, class: the fold decided by item id alone, not by what the rider's own row is (a state
    # row with its status and controls) nor by which pull request the lead's row is on.
    def test_a_rider_with_a_state_row_of_its_own_keeps_that_row_and_its_controls(self):
        """A rider that waits on a pull request of its own is that PR row, with its Open PR link: only a rider's
        open or suggested row folds. The other rider still folds."""
        lead, riders, answers = self.rider_answers()
        mine = "https://github.com/example/system/pull/77"
        answers["/api/queue"][1]["prs"]["rows"].append(
            {"item": riders[0], "title": "Rider 0", "repo": str(self.checkout), "url": mine,
             "lane": "awaiting_you", "on": "you", "since": NOW, "waited": 60})
        out = self.run_view("open('system'); R.html = ELS.queue.html;", search="?show=open", answers=answers)
        rows = out["R"]["html"].split('<tr class="child"')[1:]
        own = [tr for tr in rows if f'data-pr="{riders[0]}"' in tr]
        self.assertEqual(len(own), 1, rows)
        self.assertIn(f'href="{mine}"', own[0])
        self.assertEqual([tr for tr in rows if f'data-item="{riders[1]}"' in tr], [])

    def test_riders_of_another_pull_request_than_the_leads_row_keep_their_rows(self):
        """A rider names its draft by number. A lead whose row is on another pull request (the draft was replaced),
        one whose number only starts the same, or on none that is known, folds nothing and lists no rider."""
        for url in ("https://github.com/example/system/pull/61", "https://github.com/example/system/pull/600", None):
            with self.subTest(url=url):
                self.setUp()
                lead, riders, answers = self.rider_answers()
                answers["/api/queue"][1]["prs"]["rows"][0]["url"] = url
                out = self.run_view("open('system'); R.html = ELS.queue.html;", search="?show=open", answers=answers)
                rows = out["R"]["html"].split('<tr class="child"')[1:]
                for rider in riders:
                    self.assertEqual(len([tr for tr in rows if f'data-item="{rider}"' in tr]), 1, (url, rider))
                self.assertNotIn("riders on #60", out["R"]["html"])

    def test_a_leads_pr_wait_outranks_a_run_that_still_names_the_old_draft(self):
        """sd:12922 round 4: a lead that waits on replacement PR #61 can still have a run in the lane whose receipt
        names draft #60. The lead's row links #61, so #60's riders keep their rows and are not listed beside it."""
        lead, riders, answers = self.rider_answers()
        answers["/api/queue"][1]["prs"]["rows"][0]["url"] = "https://github.com/example/system/pull/61"
        run = {**self.BUILDS["runs"][0], "step": "enqueued", "state": "merging", "why": "waits on review",
               "repo": str(self.checkout), "pull": "https://github.com/example/system/pull/60",
               "items": [{"item": lead, "build": 7, "status": "running", "title": "Lead of the PR"}]}
        answers["/api/queue/builds?show=all"] = [200, {**self.BUILDS, "runs": [run]}]
        out = self.run_view("open('system'); R.html = ELS.queue.html;", search="?show=open", answers=answers)
        rows = out["R"]["html"].split('<tr class="child"')[1:]
        for rider in riders:
            self.assertEqual(len([tr for tr in rows if f'data-item="{rider}"' in tr]), 1, rider)
        self.assertNotIn("riders on #60", out["R"]["html"])

    def test_riders_fold_under_a_lead_whose_one_row_is_its_lane_entry(self):
        """sd:13216: a lead in the lane has no PR wait (the lane row stands for it) and, once its run ends, no
        run: its riders kept their rows. Its entry's `pull`, the branch's receipt, names the draft they ride."""
        lead, riders, answers = self.rider_answers(pr=False)
        doc = answers["/api/queue"][1]
        nxt = next(r for r in doc["lanes"][0]["rows"] if r["state"] == "next")
        for pull, folds in (("https://github.com/example/system/pull/60", True),
                            ("https://github.com/example/system/pull/61", False), ("", False)):
            with self.subTest(pull=pull):
                doc["lanes"][0]["rows"] = [{**nxt, "item": lead, "title": "Lead of the PR", "pull": pull}]
                out = self.run_view("open('system'); R.html = ELS.queue.html;", search="?show=open", answers=answers)
                rows = out["R"]["html"].split('<tr class="child"')[1:]
                for rider in riders:
                    self.assertEqual(len([tr for tr in rows if f'data-item="{rider}"' in tr]), 0 if folds else 1,
                                     (pull, rider))
                self.assertEqual("2 riders on #60" in out["R"]["html"], folds, pull)

    # sd:13216 review, class: a superseded source of the lead's pull request joined the current one in leadPulls.
    # Instances: an open run beside an old blocked entry, a live entry beside an old blocked one, and two blocked
    # entries (the lead's own and an old bundle's that closes it) that name different pull requests.
    def test_an_old_blocked_entry_never_joins_the_leads_newer_pull_request(self):
        """sd:13216 review: an old blocked bundle entry that closes the lead still names replaced draft #60. The
        newer source answers alone: an open run, else a live entry, else blocked entries that agree."""
        lead, riders, answers = self.rider_answers(pr=False)
        doc = answers["/api/queue"][1]
        rows = doc["lanes"][0]["rows"]
        nxt = next(r for r in rows if r["state"] == "next")
        stop = next(r for r in rows if r["state"] == "blocked" and r["status"] != "prepared")
        old = {**stop, "item": 50, "closes": [lead], "pull": "https://github.com/example/system/pull/60"}
        mine = lambda state, n: {**(nxt if state == "next" else stop), "item": lead, "title": "Lead of the PR",  # noqa: E731
                                 "closes": [], "pull": f"https://github.com/example/system/pull/{n}"}
        run = {**self.BUILDS["runs"][0], "repo": str(self.checkout), "pull": "https://github.com/example/system/pull/61",
               "items": [{"item": lead, "build": 7, "status": "running", "title": "Lead of the PR"}]}
        cases: tuple[tuple[str, list, list, bool], ...] = (  # (name, lane rows, runs, folds)
            ("run on #61", [old], [run], False),
            ("run with no pull yet", [old], [{**run, "pull": ""}], False),
            ("live entry on #61", [mine("next", 61), old], [], False),
            ("blocked entries disagree", [mine("blocked", 61), old], [], False),
            ("live entry on #60 outranks a blocked #61", [mine("next", 60), {**old, "pull": mine("next", 61)["pull"]}], [], True),
            ("blocked entries agree", [mine("blocked", 60), old], [], True),
        )
        for name, lane, runs, folds in cases:
            with self.subTest(name):
                doc["lanes"][0]["rows"] = lane
                answers["/api/queue/builds?show=all"] = [200, {**self.BUILDS, "runs": runs}]
                out = self.run_view("open('system'); R.html = ELS.queue.html;", search="?show=open", answers=answers)
                drawn = out["R"]["html"].split('<tr class="child"')[1:]
                for rider in riders:
                    self.assertEqual(len([tr for tr in drawn if f'data-item="{rider}"' in tr]), 0 if folds else 1,
                                     (name, rider))
                self.assertEqual("2 riders on #60" in out["R"]["html"], folds, name)

    def test_a_failed_read_folds_no_rider_by_an_older_source(self):
        """sd:13216 lane review: with the builds or PR waits unread, a replaced draft's old lane entry answered for the
        lead and hid its riders. A source that outranks the entry and was not read leaves every rider its own row."""
        lead, riders, answers = self.rider_answers(pr=False)
        doc = answers["/api/queue"][1]
        stop = next(r for r in doc["lanes"][0]["rows"] if r["state"] == "blocked" and r["status"] != "prepared")
        doc["lanes"][0]["rows"] = [{**stop, "item": lead, "title": "Lead of the PR", "closes": [],
                                    "pull": "https://github.com/example/system/pull/60"}]
        read, waits = [200, {**self.BUILDS, "runs": []}], doc["prs"]
        for name, builds, prs, folds in (("both read", read, waits, True),
                                         ("builds failed", [500, {"error": "busy"}], waits, False),
                                         ("builds answered an error", [200, {"error": "busy"}], waits, False),
                                         ("PR waits failed", read, {"rows": [], "error": "busy"}, False)):
            with self.subTest(name):
                answers["/api/queue/builds?show=all"], doc["prs"] = builds, prs
                out = self.run_view("open('system'); R.html = ELS.queue.html;", search="?show=open", answers=answers)
                drawn = out["R"]["html"].split('<tr class="child"')[1:]
                for rider in riders:
                    self.assertEqual(len([tr for tr in drawn if f'data-item="{rider}"' in tr]), 0 if folds else 1,
                                     (name, rider))

    def test_a_click_on_a_folded_riders_link_opens_the_rider_not_the_leads_details(self):
        """sd:12922 review: the lead's row is selectable, and its click handler cancelled a plain click on any link in
        it, so a rider's link selected the lead. A rider's link is left to the browser, which opens the rider."""
        lead, riders, answers = self.rider_answers()
        click = ("const hit = (id, inRiders) => { const e = { prevented: false, preventDefault() { this.prevented = true; },"
                 " target: { closest: s => s === 'a' ? { target: '' } : s === '.riders' ? (inRiders ? {} : null)"
                 " : s === 'tr[data-id]' ? { dataset: { id } } : null } };"
                 " ELS.queue.listeners.click[0](e); return [e.prevented, new URLSearchParams(location.search).get('row')]; };")
        self.doc["builders"] = {"rows": [self.BUILDS["runs"][0]], "error": ""}  # Today lists the run, so its row selects
        out = self.run_view(click + " open('system'); R.before = new URLSearchParams(location.search).get('row');"
                            " R.rider = hit('run:r1', true); R.own = hit('run:r1', false);", answers=answers)
        self.assertEqual(out["R"]["rider"], [False, out["R"]["before"]], "a rider's link opens the rider, selects nothing")
        self.assertEqual(out["R"]["own"], [True, "run:r1"], "the row's own link still selects it")

    def test_a_parked_items_blocked_rows_keep_their_controls_beside_its_pr_wait(self):
        """sd:12787 review: a parked item's blocked build or failed lane entry moved aside to its Parked row, and its
        PR wait then took the item, so no Parked row was drawn and Retry and Cancel were lost. Each is its own row,
        with its controls and its Open PR link; no PR row and no Parked row beside it."""
        built, _ = self.parked_answers(self.checkout)
        made, answers = self.parked_answers(self.checkout)
        self.list(self.entries() + [{"item": made, "title": "Set aside", "status": "failed", "step": "prepare",
                                     "reason": "gate failed", "finished_at": NOW}])
        asg = {"id": 90, "lead": 90, "item": built, "title": "Set aside", "repo": str(self.checkout),
               "why": "build run ended", "since": NOW, "retry": {"allowed": True, "reason": ""},
               "cancel": {"allowed": True, "reason": ""}}
        answers["/api/queue/runner"] = [200, {**self.RUNNER, "blocked": [asg]}]
        lanes = queue_screen.document(self.connection, now=NOW)
        answers["/api/queue"] = [200, lanes]
        lanes["prs"] = {"error": "", "rows": [
            {"item": i, "title": "Waits", "repo": str(self.checkout), "url": f"https://github.com/example/system/pull/{i}",
             "lane": "awaiting_you", "on": "you", "since": "2026-09-06T11:00:00+00:00", "waited": 3600}
            for i in (built, made)]}
        out = self.run_view(self.TILE + " R.html = ELS.queue.html; tile('system', 'parked'); R.kids = kids();"
                            " tile('system', 'blocked'); R.blocked = ELS.queue.html;", answers=answers, search="?show=parked")
        self.assertNotIn("parked", out["R"]["kids"])
        self.assertIn(" 0 parked", self.repo_detail(out["R"]["html"], "system")[1])
        build = out["R"]["blocked"].split('data-asg-row="90"')[1].split("</tr>")[0]
        self.assertIn('data-asg="retry" data-id="90"', build)
        self.assertIn('data-asg="cancel" data-id="90"', build)
        self.assertIn(f"https://github.com/example/system/pull/{built}", build)
        entry = out["R"]["blocked"].split(f'data-id="entry:{self.checkout}:{made}"')[1].split("</tr>")[0]
        self.assertIn(f'data-act="retry" data-item="{made}"', entry)
        self.assertIn(f"https://github.com/example/system/pull/{made}", entry)
        for i in (built, made):
            self.assertNotIn(f'data-pr="{i}"', out["R"]["blocked"])

    def test_a_parked_items_blocked_build_keeps_its_controls_beside_a_live_build_of_it(self):
        """sd:12787 review, the same class: a live build row took the parked item first, so the blocked build moved
        aside to a Parked row that was never drawn. The blocked build stays its own row with Retry and Cancel."""
        built, answers = self.parked_answers(self.checkout)
        asg = {"id": 90, "lead": 90, "item": built, "title": "Set aside", "repo": str(self.checkout),
               "why": "build run ended", "since": NOW, "retry": {"allowed": True, "reason": ""},
               "cancel": {"allowed": True, "reason": ""}}
        live = {"id": 91, "item": built, "title": "Set aside", "repo": str(self.checkout), "role": "builder",
                "provider": "claude", "status": "queued", "lane": "serial", "queued_at": NOW, "started": None,
                "ended": None}
        answers["/api/queue/runner"] = [200, {**self.RUNNER, "live": self.RUNNER["live"] + [live], "blocked": [asg]}]
        out = self.run_view(self.TILE + " R.html = ELS.queue.html; tile('system', 'parked'); R.kids = kids();"
                            " tile('system', 'blocked'); R.blocked = ELS.queue.html;", answers=answers, search="?show=parked")
        self.assertNotIn("parked", out["R"]["kids"])
        build = out["R"]["blocked"].split('data-asg-row="90"')[1].split("</tr>")[0]
        self.assertIn('data-asg="retry" data-id="90"', build)
        self.assertIn('data-asg="cancel" data-id="90"', build)

    def test_a_parked_row_names_its_type_parked(self):
        made, answers = self.parked_answers(self.checkout)
        out = self.run_view(self.TILE + " tile('system', 'parked'); R.html = ELS.queue.html;", answers=answers, search="?show=parked")
        row = re.search(rf'<tr class="child" data-type="parked" data-item="{made}".*?</td>', out["R"]["html"], re.S).group(0)
        self.assertTrue(row.endswith("</span>parked</td>"), row)

    def test_opening_a_parked_only_repo_shows_its_parked_rows(self):
        solo = self.checkout.parent / "solo"
        made, answers = self.parked_answers(solo)
        out = self.run_view("open('solo'); R.kids = kids();", answers=answers, search="?show=parked")
        self.assertEqual(out["R"]["kids"], ["parked"])

    def test_a_parked_row_shows_only_while_parked_is_on(self):
        # sd:12211: Parked is a ?show= key; without it no parked row shows.
        made, answers = self.parked_answers(self.checkout)
        out = self.run_view("open('system'); R.kids = kids();", answers=answers)
        self.assertNotIn("parked", out["R"]["kids"])

    def test_a_pr_wait_counts_in_the_review_box_not_in_blocked(self):
        self.doc["advisories"]["show"] = True  # sd:12211: every box counts
        # pack sd:8083 (operator 2026-11-07): "still not seeing a row tile counter in the queue list for waiting on
        # a review". A repo with one PR wait on you shows a review box of 1, lit caution, and blocked 0.
        lanes = queue_screen.document(self.connection, now=NOW)
        lanes["prs"] = {"error": "", "rows": [
            {"item": 90, "title": "Waits", "repo": "~/repos/example/solo", "url": "https://github.com/example/solo/pull/90",
             "lane": "awaiting_you", "on": "you", "since": "2026-09-06T11:00:00+00:00", "waited": 3600}]}
        out = self.run_view("R.html = ELS.queue.html;", answers={"/api/queue": [200, lanes]}, search="?show=suggested,parked")
        extra, attrs, body = self.repo_detail(out["R"]["html"], "solo")
        self.assertEqual(attrs, ' aria-label="0 suggested, 0 working, 0 building, 0 next, 1 review, 0 merging, 0 blocked, 0 advisory, 0 parked"')
        boxes = re.findall(r'<span class="pip([^"]*)" title="([^"]*)">(\d+)</span>', body)
        self.assertEqual([(c, n) for c, _, n in boxes], [("", "0"), ("", "0"), ("", "0"), ("", "0"), ("", "0"), (" caution", "1"), ("", "0"), ("", "0"), ("", "0")])
        self.assertEqual(boxes[5][1], "1 · Review: the lane&#39;s merge review and gate run on the pull request. 1 on you, 0 on reviewers.")
        solo = re.search(r'<tr class="repo" data-repo="~/repos/example/solo".*?</tr>', out["R"]["html"], re.S).group(0)
        self.assertIn('<td class="num"></td>', solo, "the box says it; the num cell repeats nothing")

    def test_the_review_box_stands_after_next_and_before_merging(self):
        self.doc["advisories"]["show"] = True  # sd:12211: every box counts
        # sd:15969 (operator 2026-12-26): next, review, merging, in the boxes and the label. The review box keeps its caution lamp when a PR waits on you (ruling #49051), and not otherwise.
        def wait(on):
            return {"item": 90, "title": "Waits", "repo": "~/repos/example/solo", "url": "https://github.com/example/solo/pull/90",
                    "lane": "awaiting_you", "on": on, "since": "2026-09-06T11:00:00+00:00", "waited": 3600}
        for on, lamp in (("you", " caution"), ("reviewers", " on")):
            with self.subTest(on=on):
                lanes = queue_screen.document(self.connection, now=NOW)
                lanes["prs"] = {"error": "", "rows": [wait(on)]}
                html = self.run_view("R.html = ELS.queue.html;", answers={"/api/queue": [200, lanes]}, search="?show=suggested,parked")["R"]["html"]
                extra, attrs, body = self.repo_detail(html, "solo")
                self.assertEqual(attrs, ' aria-label="0 suggested, 0 working, 0 building, 0 next, 1 review, 0 merging, 0 blocked, 0 advisory, 0 parked"')
                boxes = re.findall(r'<span class="pip([^"]*)" title="\d+ · (\w+):', body)
                self.assertEqual(boxes, [("", "Parked"), ("", "Suggested"), ("", "Working"), ("", "Building"), ("", "Next"), (lamp, "Review"),
                                         ("", "Merging"), ("", "Blocked"), ("", "Advisory")])

    # pack sd:8138 (operator 2026-11-08): a repo row's count tiles filter its sub-rows.
    TILE = ("const tile = (repo, t, disabled = false) => ELS.queue.listeners.click[0]({ target: { closest: s =>"
            " s === 'button[data-tile]' ? { disabled, dataset: { repo: keyOf(repo), tile: t } } : null } });"
            " const showAll = repo => ELS.queue.listeners.click[0]({ target: { closest: s =>"
            " s === 'button[data-tile-clear]' ? { dataset: { tileClear: keyOf(repo) } } : null } });"
            " const pressed = repo => [...(ELS.queue.html.split(`data-repo=\"${keyOf(repo)}\" aria-expanded`)[1] || '').split('</tr>')[0]"
            ".matchAll(/data-tile=\"(\\w+)\" aria-pressed=\"(true|false)\"/g)].map(m => m[1] + ':' + m[2]);")

    def test_a_tile_click_opens_its_repo_and_shows_only_that_tiles_rows(self):
        out = self.run_view(self.TILE + " tile('system', 'next'); R.repos = repos(); R.kids = kids(); R.html = ELS.queue.html;")
        self.assertIn("system:true", out["R"]["repos"])
        self.assertEqual(out["R"]["kids"], ["next", "next"])
        self.assertRegex(out["R"]["html"], rf'<button type="button" class="linkbtn" data-tile-clear="{re.escape(str(self.checkout))}">'
                                           r'2 next \(\d+ rows\) · Show all</button>')

    def test_each_tiles_line_counts_its_own_rows_beside_the_repos(self):
        """sd:8565 fault 5 (#53336): 'Showing blocked: 0 of 180' read as 180 blocked; every tile says '<n> <box> (<N> rows)'."""
        boxes = ["merging", "review", "next", "building", "working", "blocked", "advisory", "suggested", "parked"]
        out = self.run_view(self.TILE + " R.lines = {}; for (const b of " + json.dumps(boxes) + ") { tile('system', b);"
                            " const m = ELS.queue.html.match(/data-tile-clear=\"[^\"]*\\/system\">([^<]*)</); R.lines[b] = m ? m[1] : null;"
                            " tile('system', b); }", search="?show=suggested")
        for box in boxes:
            line = out["R"]["lines"][box]
            if line is None:
                continue  # a zero box is disabled in the page, but the stand-in click still presses it
            self.assertRegex(line, rf"^\d+ {box} \(\d+ rows?\) · Show all$", box)
        self.assertTrue(any(out["R"]["lines"].values()))

    def test_a_second_click_on_the_tile_or_show_all_restores_every_row(self):
        out = self.run_view(self.TILE + " open('system'); R.all = kids(); tile('system', 'next'); tile('system', 'next');"
                            " R.again = kids(); R.repos = repos(); tile('system', 'blocked'); R.blocked = kids();"
                            " showAll('system'); R.shown = kids(); R.html = ELS.queue.html;")
        self.assertEqual(out["R"]["again"], out["R"]["all"])
        self.assertIn("system:true", out["R"]["repos"], "the second click clears the filter, not the repo")
        self.assertEqual(out["R"]["blocked"], ["blocked"], "item 5, prepared, is in review (sd:12787)")
        self.assertEqual(out["R"]["shown"], out["R"]["all"])
        self.assertNotIn("data-tile-clear", out["R"]["html"])

    def test_aria_pressed_follows_the_one_tile_that_filters(self):
        out = self.run_view(self.TILE + " R.before = pressed('system'); tile('system', 'working'); R.working = pressed('system');"
                            " tile('system', 'next'); R.next = pressed('system'); open('system'); R.closed = pressed('system');"
                            " open('system'); R.reopened = kids();")
        # Advisories, Suggested and Parked are off: no box (sd:15299, sd:15386).
        boxes = ["working", "building", "next", "review", "merging", "blocked"]
        self.assertEqual(out["R"]["before"], [f"{b}:false" for b in boxes])
        self.assertEqual(out["R"]["working"], [f"{b}:{str(b == 'working').lower()}" for b in boxes])
        self.assertEqual(out["R"]["next"], [f"{b}:{str(b == 'next').lower()}" for b in boxes], "another tile switches")
        self.assertEqual(out["R"]["closed"], [f"{b}:false" for b in boxes], "closing the repo clears its tile")
        self.assertEqual(out["R"]["reopened"].count("working"), 3)

    def test_a_zero_tile_is_disabled_and_does_nothing(self):
        out = self.run_view(self.TILE + " R.before = ELS.queue.html; tile('alpha', 'next', true); R.after = ELS.queue.html;"
                            " R.repos = repos();")
        self.assertEqual(out["R"]["after"], out["R"]["before"])
        self.assertIn("alpha:false", out["R"]["repos"])
        self.assertRegex(out["R"]["before"], r'data-repo="/repos/alpha" data-tile="next" aria-pressed="false"[^>]* disabled>')
        self.assertNotRegex(out["R"]["before"], r'data-repo="/repos/alpha" data-tile="building" aria-pressed="false"[^>]* disabled>')

    def test_the_suggested_tile_is_off_with_the_suggested_filter_off(self):
        # sd:12211, sd:15386: the box follows its filter: off, it is not drawn.
        out = self.run_view("R.html = ELS.queue.html; R.filters = ELS['queue-filters'].html;")
        self.assertIn('data-v="suggested" aria-pressed="false"', out["R"]["filters"])
        body = self.repo_detail(out["R"]["html"], "system")[2]
        self.assertNotIn('data-tile="suggested"', body)
        on = self.run_view(self.TILE + " tile('system', 'suggested'); R.kids = kids();", search="?show=suggested")
        self.assertEqual(on["R"]["kids"], ["suggested"] * 4)

    def test_a_pressed_review_tile_keeps_its_caution_lamp_and_gets_the_ring(self):
        # Rulings #49024 and #49052: a ring around the tile, no fill change; the review tile stays caution.
        lanes = queue_screen.document(self.connection, now=NOW)
        lanes["prs"] = {"error": "", "rows": [
            {"item": 90, "title": "Waits", "repo": "~/repos/example/solo", "url": "https://github.com/example/solo/pull/90",
             "lane": "awaiting_you", "on": "you", "since": "2026-09-06T11:00:00+00:00", "waited": 3600}]}
        out = self.run_view(self.TILE + " tile('solo', 'review'); R.html = ELS.queue.html; R.kids = kids();",
                            answers={"/api/queue": [200, lanes]})
        self.assertRegex(out["R"]["html"], r'data-repo="~/repos/example/solo" data-tile="review" aria-pressed="true"[^>]*>'
                                           r'<span class="pip caution" title="1 · Review:')
        self.assertEqual(out["R"]["kids"], ["blocked"])
        css = (Path(__file__).resolve().parents[1] / "sd_dashboard/v2/static/today.css").read_text()
        self.assertIn('.queue .tile[aria-pressed="true"] .pip { box-shadow: 0 0 0 2px var(--color-ink); }', css)
        self.assertRegex(css, r'@media \(forced-colors: active\) \{[^}]*\.queue \.tile\[aria-pressed="true"\] \.pip '
                              r'\{ outline: 2px solid Highlight;')
        self.assertIn(".queue .tile:focus-visible { outline: 2px solid var(--color-focus);", css)

    def test_the_count_tiles_stay_in_one_row_on_a_touch_screen(self):
        # sd:8189: shell.css makes a td's direct button a grid block on touch; the tiles must stay inline.
        static = Path(__file__).resolve().parents[1] / "sd_dashboard/v2/static"
        self.assertIn("td > button:not(.btn, .icon-btn, .chip, .help)", (static / "shell.css").read_text())
        css = (static / "today.css").read_text()
        self.assertRegex(css, r"@media \(pointer: coarse\) \{ \.queue \.pipe > \.tile \{ display: inline-grid; \} \}")

    def test_a_prepared_entry_whose_pr_waits_on_review_is_one_row_that_leads_with_the_wait(self):
        # pack sd:7859: item 5 stopped prepared in a manual-merge lane; its PR waits on reviewers. One row, Approve kept.
        lanes = queue_screen.document(self.connection, now=NOW)
        lanes["prs"] = {"error": "", "rows": [
            {"item": 5, "title": "Prepared only", "repo": "~/repos/example/system", "url": "https://github.com/example/system/pull/5",
             "lane": "awaiting_them", "on": "reviewers", "since": "2026-09-06T10:00:00+00:00", "waited": 7200}]}
        out = self.run_view("open('system'); R.html = ELS.queue.html;", answers={"/api/queue": [200, lanes]})
        rows = re.findall(r'<tr class="child" data-type="blocked"[^>]*data-pr="5">(.*?)</tr>', out["R"]["html"], re.S)
        self.assertEqual(len(rows), 1, "the lane row and the PR wait are one row")
        self.assertIn("<b>blocked: PR</b> · on reviewers · waited 2h 0m", rows[0])
        self.assertIn('<span class="sr">waiting · </span>blocked', rows[0])
        self.assertIn('data-act="approve" data-item="5"', rows[0])
        self.assertIn('href="https://github.com/example/system/pull/5"', rows[0])
        self.assertEqual(out["R"]["html"].count('data-item="5"'), 2, "Retry and Approve, on that one row")

    def test_an_item_is_one_row_in_the_box_of_its_current_state(self):
        """sd:12787 (operator 2026-12-06): one item that is a lane entry, a PR wait, a suggested task and an
        advisory drew a next row, a PR row, a suggested row and an advisory row. Its lane state wins: one next
        row, counted in next alone."""
        from sd_dashboard import tasks_screen
        item = self.item("Once only", kind="task", priority=2, repo=str(self.checkout))
        self.connection.execute("UPDATE item SET source = 'task-ref', external_id = ? WHERE id = ?",
                                (f"advisory:sd:{item}", item))
        self.list(self.entries() + [{"item": item, "title": "Once only", "status": "pending", "expected_head": "d" * 40}])
        lanes = queue_screen.document(self.connection, now=NOW)
        lanes["prs"] = {"error": "", "rows": [
            {"item": item, "title": "Once only", "repo": str(self.checkout), "url": "https://github.com/example/system/pull/77",
             "lane": "awaiting_you", "on": "you", "since": "2026-09-06T10:00:00+00:00", "waited": 60}]}
        self.doc["queues"]["suggested"] = as_suggested(self.READY) + [
            {"id": item, "repo": self.SYSTEM, "title": "Once only", "status": "ready", "why": "ready", "due": None,
             "priority": 2, "since": NOW}]
        self.doc["advisories"] = {"key": "dashboard.queue_advisories", "ids": [item], "row": "on", "show": True, "error": ""}
        answers = {"/api/queue": [200, lanes], "/api/tasks": [200, tasks_screen.document(self.connection, now=NOW)]}
        out = self.run_view(self.TILE + " open('system'); R.html = ELS.queue.html; tile('system', 'advisory');"
                            " R.adv = kids();", search="?show=suggested,open", answers=answers)
        _, attrs, _ = self.repo_detail(out["R"]["html"], "system")
        # Review's one is item 5, the fixture's prepared entry; the item adds one to next and nothing else.
        self.assertEqual(attrs, ' aria-label="4 suggested, 3 working, 0 building, 3 next, 1 review, 1 merging,'
                                ' 1 blocked, 0 advisory, parked off"')
        rows = [tr.split('"')[1] for tr in out["R"]["html"].split('<tr class="child" data-type=')[1:]
                if f'>#{item} Once only</a>' in tr]
        self.assertEqual(rows, ["next"])
        self.assertEqual(out["R"]["adv"], [])

    def test_a_prepared_entry_with_no_pr_wait_read_counts_in_review_not_blocked(self):
        """sd:12787, folding sd:12570's check: a prepared entry in a manual-merge lane waits on review, so it
        counts in review and says so; a skipped one stays blocked."""
        out = self.run_view("open('system'); R.html = ELS.queue.html;")
        _, attrs, _ = self.repo_detail(out["R"]["html"], "system")
        self.assertIn(" 1 review, ", attrs)
        self.assertIn(" 1 blocked, ", attrs)
        row = re.search(rf'<tr class="child" data-type="blocked" data-id="entry:{re.escape(str(self.checkout))}:5".*?</tr>',
                        out["R"]["html"], re.S)
        assert row is not None
        self.assertIn("<b>awaiting review</b> · ", row.group(0))
        tally = self.run_view("R.tally = ELS['queue-tally'].html;")["R"]["tally"]
        self.assertIn("<span>1 blocked</span>", tally, "in review, it is not blocked in the headline either")
        self.assertIn("<span>1 PR review: 1 on you, 0 on reviewers</span>", tally)

    def test_a_merge_its_pull_request_holds_draws_a_wait_not_a_failure(self):
        """sd:15119: the row said `failed at merge` in the failure tone; a real failure beside it still does."""
        def held(item, code):
            return {"item": item, "title": f"Held {item}", "status": "failed", "step": "merge", "code": code,
                    "expected_head": "f" * 40, "reason": f"refused: {code}", "finished_at": NOW}
        self.list(self.entries() + [held(5, "approval_required"), held(6, "ci_pending"), held(7, "ci_not_passing")])
        html = self.run_view("open('system'); R.html = ELS.queue.html;")["R"]["html"]
        rows = {}
        for item in (5, 6, 7):
            [rows[item]] = re.findall(rf'<tr class="child" data-type="blocked" data-id="entry:[^"]*:{item}".*?</tr>', html, re.S)
        for item in (5, 6):
            self.assertIn(" · waits on PR · ", rows[item])
            self.assertNotIn("failed at merge", rows[item])
            self.assertNotIn("g-warning", rows[item])
        self.assertIn("<b>awaiting review</b> · ", rows[5])
        self.assertNotIn("awaiting review", rows[6], "a running check waits on no person")
        self.assertIn(" · failed at merge · ", rows[7])
        self.assertIn("g-warning", rows[7])

    def observe(self, number, *, author, why, requested=(), repo="example/anvil", state="open", reviews=(),
                draft=False):
        """An open pull request observed with no item: the operator is `1`, `author` is the writer's id."""
        from sd_db import contributions

        url = f"https://github.com/{repo}/pull/{number}"
        # sd:8116: `pr_rows` reads the real clock in these tests, and a reading over a day old is no current wait.
        observed = {"complete": True, "observed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "operator": {"id": "1", "login": "operator"},
                    "author": {"id": author, "login": f"user{author}"}, "repo": repo, "title": f"Pull {number}",
                    "state": state, "head": "a" * 40, "base": "b" * 40, "draft": draft, "mergeable": "mergeable",
                    "ci": "pending", "ci_head": "a" * 40, "ci_ids": [], "why": list(why),
                    "requested_reviewers": list(requested), "blocking_labels": [], "labels": [], "events": [],
                    "reviews": [{"id": f"review:{n}", "actor_id": "1", "state": state_, "at": "2026-09-06T10:00:00Z"}
                                for n, state_ in enumerate(reviews)]}
        contributions.observe_pull(self.connection, url, observed, expected_revision=contributions.snapshot(
            self.connection, "github:" + url)["revision"])
        self.connection.commit()
        return url

    def test_a_pr_with_no_item_waits_in_its_repos_review_box_in_both_directions(self):
        # sd:8142 (operator 2026-11-08): every open PR that names the operator counts, not only an item's pull_url.
        # Mine waits on reviewers; another's that asks my review by name or @mentions me waits on me. A team-only
        # request, or a closed PR, is no row.
        mine = self.observe(1, author="1", why=["author"])
        asked = self.observe(2, author="2", why=["review-requested"], requested=["operator"])
        named = self.observe(3, author="2", why=["mentioned"])
        self.observe(4, author="2", why=["review-requested"], requested=[])
        self.observe(5, author="1", why=["author"], state="closed")
        # A PR the operator already reviewed waits on its author: GitHub drops them from requested_reviewers.
        self.observe(6, author="2", why=["review-requested"], requested=[], reviews=["APPROVED"])
        self.observe(7, author="2", why=["review-requested"], requested=["someone"], reviews=["CHANGES_REQUESTED"])
        rows = queue_screen.pr_rows(self.connection, [], time.time())
        self.assertEqual(rows["error"], "")
        found = {r["url"]: (r["item"], r["repo"], r["on"]) for r in rows["rows"]}
        self.assertEqual(found, {mine: (None, "example/anvil", "reviewers"), asked: (None, "example/anvil", "you"),
                                 named: (None, "example/anvil", "you")})
        out = self.run_view("open('anvil'); R.html = ELS.queue.html; R.tally = ELS['queue-tally'].html;")
        extra, attrs, body = self.repo_detail(out["R"]["html"], "anvil")
        self.assertEqual(attrs, ' aria-label="suggested off, 0 working, 0 building, 0 next, 3 review, 0 merging, 0 blocked, advisory off, parked off"')
        row = re.search(r'<tr class="child" data-type="blocked" data-pr="' + re.escape(named) + r'">(.*?)</tr>',
                        out["R"]["html"], re.S).group(1)
        self.assertIn(f'<a href="{named}" target="_blank" rel="noopener noreferrer">example/anvil#3 Pull 3</a>', row)
        self.assertIn("<b>blocked: PR</b> · on you", row)
        self.assertIn("<span>4 PR review: 3 on you, 1 on reviewers</span>", out["R"]["tally"], "with item 5's prepared entry")

    def test_a_pr_the_operator_already_answered_no_longer_waits_on_them(self):
        # sd:8142 class pass (#49159): each `why` against reviewed or not. A review answers another's PR whether it
        # asked by name or @mentioned the operator (`mentions:@me` stays true for the PR's life); a request made
        # again after the review asks anew. The operator's own PR is not answered by their own review.
        table = (  # (why, author, requested, reviews, draft, on)
            (["review-requested"], "2", ["operator"], (), False, "you"),
            (["review-requested"], "2", [], ["APPROVED"], False, None),
            (["review-requested"], "2", ["operator"], ["COMMENTED"], False, "you"),
            (["mentioned"], "2", [], (), False, "you"),
            (["mentioned"], "2", [], ["APPROVED"], False, None),
            (["mentioned"], "2", [], ["COMMENTED"], False, None),
            (["mentioned", "review-requested"], "2", ["operator"], ["CHANGES_REQUESTED"], False, "you"),
            (["author"], "1", [], (), False, "reviewers"),
            (["author"], "1", [], ["COMMENTED"], False, "reviewers"),
            (["author"], "1", [], (), True, "you"),
            (["author"], "1", [], ["COMMENTED"], True, "you"),
        )
        want = {}
        for number, (why, author, requested, reviews, draft, on) in enumerate(table, start=10):
            url = self.observe(number, author=author, why=why, requested=requested, reviews=reviews, draft=draft)
            want[url] = on
        rows = queue_screen.pr_rows(self.connection, [], time.time())
        found = {r["url"]: r["on"] for r in rows["rows"]}
        for (why, _author, requested, reviews, draft, _on), url in zip(table, want, strict=True):
            with self.subTest(why=why, requested=requested, reviews=reviews, draft=draft):
                self.assertEqual(found.get(url), want[url])

    def test_an_unmanaged_builds_draft_is_blocked_on_its_pr_and_waits_on_you(self):
        # pack sd:7868 (operator 2026-11-06): a build in an unmanaged repository ends in a draft PR the operator must
        # mark ready. From the real observation, not a written row: the draft reads `awaiting_you`, so Queue draws the
        # item blocked by that PR, linked, as needing the operator.
        from sd_db import contributions
        from sd_db.writes import create_item

        repo = Path(self.tmp.name) / "anvil"
        upsert_repo(self.connection, str(repo), remote="https://github.com/example/anvil.git", managed=0)
        item = create_item(self.connection, kind="task", title="Built in a third-party repository", repo=str(repo),
                           status="in_progress")
        url = "https://github.com/example/anvil/pull/41"
        contributions.configure(self.connection, item, {"pull_url": url}, who="build")
        observed = {"complete": True, "observed_at": "2026-09-06T11:00:00Z", "operator": {"id": "1", "login": "author"},
                    "author": {"id": "1", "login": "author"}, "repo": "example/anvil", "title": "Built",
                    "state": "open", "head": "a" * 40, "base": "b" * 40, "draft": True, "mergeable": "mergeable",
                    "ci": "success", "ci_head": "a" * 40, "ci_ids": ["check:1"], "why": ["author"],
                    "blocking_labels": [], "labels": [], "reviews": [], "events": []}
        contributions.observe_pull(self.connection, url, observed, expected_revision=contributions.snapshot(
            self.connection, "github:" + url)["revision"])
        self.connection.commit()
        # pack sd:8137: a review box sorts its repo high, so open the one repo, not each in turn.
        out = self.run_view("open('anvil'); R.open = ELS.queue.html;")
        rows = dict(re.findall(r'<tr class="child" data-type="blocked" data-pr="(\d+)">(.*?)</tr>', out["R"]["open"],
                               re.S))
        self.assertIn(str(item), rows, out["R"]["open"][-3000:])
        self.assertIn("<b>blocked: PR</b> · on you", rows[str(item)])
        self.assertIn(f'href="{url}"', rows[str(item)])
        self.assertIn('<span class="sr">needs you · </span>blocked', rows[str(item)])

    def test_a_pr_wait_that_was_not_read_is_said_under_the_table(self):
        lanes = queue_screen.document(self.connection, now=NOW)
        lanes["prs"] = {"rows": [], "error": "pull-request waits were not read: OperationalError: database is locked"}
        out = self.run_view("R.note = ELS['queue-note'].textContent;", answers={"/api/queue": [200, lanes]})
        self.assertIn("pull-request waits were not read: OperationalError: database is locked", out["R"]["note"])

    def test_a_click_on_a_live_row_shows_its_details_and_keeps_its_fix_and_open_commands(self):
        out = self.run_view("open('system'); ELS.queue.listeners.click[0]({ target: { closest: s => s === 'tr[data-id]' ? "
                            "{ dataset: { id: 'live:40' } } : null } }); R.details = ELS.details.html; R.row = location.search;"
                            " R.cmds = REG.filter(c => c.on === 'live item').map(c => c.id);", search="")
        self.assertIn("Live work", out["R"]["details"])
        self.assertEqual(out["R"]["row"], "?row=live%3A40")
        self.assertEqual(sorted(out["R"]["cmds"]), ["live item.fix", "today.live.build", "today.live.open"])

    # pack sd:7271: a suggested row is an item row: a click selects it (?row=<id>), its Details are the Tasks page's
    # (task-details.js, from /api/tasks/<id>), and its act is Tasks' Build, which reads the plan before it queues.
    def suggested(self):
        from sd_dashboard import tasks_screen
        from sd_db import workflow
        item = self.item("Ship the pickup", kind="task", priority=2, repo=str(self.checkout))
        workflow.change_status(self.connection, item, "ready", who="test")
        self.doc["queues"]["rows"] = [{"queue": "ready", "id": item, "repo": "~/repos/example/system", "title": "Ship the pickup",
                                       "status": "ready", "detail": "P2", "since": NOW}] + self.READY
        self.doc["queues"]["suggested"] = as_suggested(self.doc["queues"]["rows"])
        return item, {f"/api/tasks/{item}": [200, tasks_screen.details(self.connection, item, now=NOW)]}

    PICK = ("C.rowActions = id => mk`<i data-acts=\"${id}\"></i>`; open('system'); R.html = ELS.queue.html;"
            " ELS.queue.listeners.click[0]({ target: { closest: s => s === 'tr[data-id]' ? { dataset: { id: 'ID' } } : null } });"
            " await flush(); await flush(); R.details = ELS.details.html; R.row = location.search;")

    def test_a_suggested_row_selects_and_shows_the_items_task_details(self):
        item, answers = self.suggested()
        out = self.run_view(self.PICK.replace("ID", str(item)), search="?show=suggested", answers=answers)
        self.assertIn(f'data-type="suggested" data-item="{item}" data-id="{item}" aria-selected=', out["R"]["html"])
        self.assertEqual(out["R"]["row"], f"?show=suggested&row={item}")
        self.assertIn(f"/api/tasks/{item}", out["gets"])
        # The Tasks page's Details: its editable fields, read from the item route.
        self.assertIn('id="det-title" class="fld" value="Ship the pickup"', out["R"]["details"])
        self.assertIn('id="det-status"', out["R"]["details"])

    def test_a_repeating_suggested_rows_details_show_the_lead_field(self):
        """sd:11416: Today gave task-details.js no `lead`, so a repeating task's Details had no Lead field
        though /api/tasks, which Today reads, says the store takes one."""
        from sd_dashboard import tasks_screen
        item, answers = self.suggested()
        self.connection.execute("UPDATE item SET recurrence = 'weekly', due = '2026-12-07' WHERE id = ?", (item,))
        answers[f"/api/tasks/{item}"] = [200, tasks_screen.details(self.connection, item, now=NOW)]
        answers["/api/tasks"] = [200, tasks_screen.document(self.connection, now=NOW)]
        self.assertIs(answers["/api/tasks"][1]["lead"], True)
        out = self.run_view(self.PICK.replace("ID", str(item)), search="?show=suggested", answers=answers)
        self.assertIn('id="det-lead"', out["R"]["details"])

    def test_a_shorter_lead_that_drops_the_row_keeps_its_undo(self):
        """sd:11416 review: a shorter Lead schedules the row past today, so Today's next read no longer lists
        it, and the Undo refused: 'the task is no longer listed'. The Undo writes the lead back."""
        from sd_dashboard import tasks_screen
        item, answers = self.suggested()
        self.connection.execute("UPDATE item SET recurrence = 'weekly', recurrence_lead = 30, due = '2026-12-07'"
                                " WHERE id = ?", (item,))
        answers[f"/api/tasks/{item}"] = [200, tasks_screen.details(self.connection, item, now=NOW)]
        answers["/api/tasks"] = [200, tasks_screen.document(self.connection, now=NOW)]
        detail = answers[f"/api/tasks/{item}"][1]["item"]
        echo = {k: detail[k] for k in ("id", "status", "priority", "due", "title", "recurrence", "recurrence_anchor")}
        before = (f"var ECHO = {json.dumps(echo)}, WROTE = 0; const A1 = ANSWER;\n"
                  f"ANSWER = (p, b) => {{ if (p !== '/api/items/{item}') return A1(p, b); WROTE++;\n"
                  "  DOC0.queues.rows = DOC0.queues.rows.filter(r => r.id !== ECHO.id);"
                  " DOC0.queues.suggested = DOC0.queues.suggested.filter(r => r.id !== ECHO.id);\n"
                  "  QDOCS['/api/tasks'] = [200, { ...QDOCS['/api/tasks'][1], rows: QDOCS['/api/tasks'][1].rows.filter(r => r.id !== ECHO.id) }];\n"
                  "  return [200, { item: { ...ECHO, recurrence_lead: b.recurrence_lead }, notes: [], revision: String(WROTE).repeat(64) }]; };\n")
        body = (self.PICK.replace("ID", str(item))
                + " ELS.details.listeners.change.forEach(f => f({ target: { id: 'det-lead', value: '0' } }));"
                  " await flush(); await flush(); await flush(); R.shown = ELS.details.html.includes('det-lead'); OUT.toasts.filter(t => t.undo).pop().undo();"
                  " await flush(); await flush();")
        out = self.run_view(body, search="?show=suggested", answers=answers, before=before)
        self.assertFalse(out["R"]["shown"], "the read after the write no longer lists the row")
        bodies = [{k: v for k, v in p[1].items() if k != "revision"} for p in out["posts"]]
        self.assertEqual(bodies, [{"recurrence_lead": 0}, {"recurrence_lead": 30}])

    def test_a_suggested_row_acts_with_build_and_build_reads_the_plan_first(self):
        item, answers = self.suggested()
        plan = {"read": NOW, "budget_minutes": 60, "refused": [], "room": {"machine": 4, "why": "", "cap": 6, "repo_cap": 1},
                "bundles": [{"repo": str(self.checkout), "name": "system", "room": 2, "model": "opus", "branch": "build/sd-1",
                             "items": [{"id": item, "title": "Ship the pickup", "revision": "c" * 64}]}]}
        answers[f"/api/tasks/build/plan?items={item}"] = [200, plan]
        answers["/api/tasks/build"] = [200, {"queued": [{"id": 9, "item": item, "status": "queued"}], "kickstart": {"ok": True}}]
        out = self.run_view(self.PICK.replace("ID", str(item))
                            + f" const o = C.get('{item}'), on = REG.filter(c => c.on === o.type && (!c.when || c.when(o) === true));"
                            " R.live = on.map(c => c.id); R.primary = (on.find(c => c.primary && c.primary(o)) || {}).id;"
                            " shellRun(cmd('item.build'), o); await flush();"
                            " const D = MADE.find(e => /id=\"build-h\"/.test(e.html || '')); R.shown = D ? D.html : null; R.before = OUT.posts.length;"
                            " if (D) { D.returnValue = 'build'; D.onclose(); await flush(); await flush(); await flush(); }"
                            " R.said = ELS['queue-said'].textContent;",
                            search="?show=suggested", answers=answers)
        self.assertIn(f'<i data-acts="{item}"></i>', out["R"]["html"], "the row's act cell draws its commands")
        self.assertIn("item.build", out["R"]["live"])
        self.assertEqual(out["R"]["primary"], "item.build")
        self.assertIn(f"<code>#{item}</code> Ship the pickup", out["R"]["shown"])
        self.assertEqual(out["R"]["before"], 0, "Build posts nothing before the dialog's Build")
        self.assertEqual([p[:2] for p in out["posts"]], [["/api/tasks/build", {"items": [item], "revisions": {str(item): "c" * 64}}]])
        # sd:8565 fault 1: the press says what it queued in a toast and on the queue's own line, which stays.
        self.assertIn(f"Queued #{item} for build", [t["msg"].split(" · ")[0] for t in out["toasts"]])
        self.assertTrue(out["R"]["said"].startswith(f"Queued #{item} for build"), out["R"]["said"])

    def test_a_suggested_item_with_a_queued_build_is_its_build_row_and_offers_no_build(self):
        """sd:8565 fault 1: after a press the row changed nothing; its live build now shows. sd:12787: as the
        build's working row alone, not a suggested row beside it."""
        item, answers = self.suggested()
        runner = {"live": self.RUNNER["live"] + [{**self.RUNNER["live"][1], "id": 836, "item": item, "role": "author",
                                                  "repo": "~/repos/example/system"}]}
        answers["/api/queue/runner"] = [200, runner]
        out = self.run_view(f"open('system'); R.html = ELS.queue.html; R.on = cmd('item.build').when({{ id: '{item}' }});",
                            search="?show=suggested", answers=answers)
        self.assertNotIn(f'data-type="suggested" data-item="{item}"', out["R"]["html"])
        rows = [tr for tr in out["R"]["html"].split('<tr class="child"')[1:] if f'#{item} ' in tr]
        self.assertEqual(len(rows), 1, rows)
        self.assertTrue(rows[0].startswith(' data-type="working"'), rows[0])
        self.assertIn("<b>queued</b> · build 836", rows[0])
        self.assertEqual(out["R"]["on"], "an agent run is queued for it")

    def test_the_queue_says_it_is_reading_until_today_answers(self):
        """sd:8565 fault 2: before /api/now answered, the view said 'The queue could not be read: .'"""
        out = self.run_view("R.html = ELS.queue.html;",
                            before="const A1 = ANSWER; ANSWER = (p, b) => p === '/api/now' ? new Promise(() => {}) : A1(p, b);\n")
        self.assertNotIn("could not be read", out["R"]["html"])
        self.assertIn("Reading the queue", out["R"]["html"])

    def test_a_row_link_to_a_queue_row_holds_until_the_queue_is_read(self):
        """sd:8565 fault 3: ?row= naming a lane entry gave way to Needs you's top row, read before the queue."""
        entry = f"entry:{self.checkout}:12"
        out = self.run_view("R.row = new URLSearchParams(location.search).get('row'); R.details = ELS.details.html;",
                            search="?show=&row=" + entry.replace(":", "%3A").replace("/", "%2F"))
        self.assertEqual(out["R"]["row"], entry)
        self.assertIn("Lane entry", out["R"]["details"])

    def test_a_row_link_the_queue_does_not_list_falls_back_to_the_first_row(self):
        out = self.run_view("R.row = new URLSearchParams(location.search).get('row');", search="?show=&row=entry%3Agone%3A1")
        self.assertNotEqual(out["R"]["row"], "entry:gone:1")
        self.assertIsNotNone(out["R"]["row"])

    def test_the_filter_matches_a_queue_row_by_its_item_number(self):
        """sd:8565 fault 4: the filter text left the Queue view unchanged; it now keeps the rows that carry it."""
        out = self.run_view("document.dispatchEvent(new CustomEvent('shell:filter', { detail: { q: '#12', view: 'queue' } }));"
                            " R.repos = repos(); R.kids = kids(); R.html = ELS.queue.html;")
        self.assertEqual(out["R"]["kids"], ["next"])
        self.assertIn("#12 Queue page", out["R"]["html"])
        self.assertNotIn("#3 Merge the slice", out["R"]["html"])

    def test_an_ended_build_that_stopped_says_stopped_not_blocked(self):
        """sd:8565 fault 5: an ended run read 'blocked', the word the blocked tile counts lane entries by."""
        out = self.run_view("open('gamma'); R.html = ELS.queue.html;", search="?show=ended")
        row = re.search(r'<tr class="child" data-type="ended" data-run="r0">.*?</tr>', out["R"]["html"], re.S)
        self.assertIn("<b>stopped</b> · build r0", row.group(0))

    def test_an_ended_run_names_the_earlier_runs_of_its_items_it_stands_for(self):
        """sd:12065: one ended row per set of items says how many older runs it hides; a lone run says nothing."""
        builds = {**self.BUILDS, "recent": [{**self.BUILDS["recent"][0], "earlier": 2}]}
        out = self.run_view("open('gamma'); R.html = ELS.queue.html;", search="?show=ended",
                            answers={"/api/queue/builds?show=all": [200, builds]})
        row = re.search(r'<tr class="child" data-type="ended" data-run="r0">.*?</tr>', out["R"]["html"], re.S)
        assert row is not None
        self.assertIn(" · +2 earlier runs</td>", row.group(0))
        lone = self.run_view("open('gamma'); R.html = ELS.queue.html;", search="?show=ended")
        self.assertNotIn("earlier run", lone["R"]["html"])

    def test_build_on_an_unread_suggested_row_reads_the_queue_rows_repository(self):
        """Pack sd:7275. Before Details load, Build reads the queue row: its repo path allows. A null one is no
        Suggested row since pack sd:7731, so Build finds no row and refuses."""
        item, answers = self.suggested()
        on = self.run_view(f"R.on = cmd('item.build').when({{ id: '{item}' }});", search="?show=suggested", answers=answers)
        self.assertIs(on["R"]["on"], True)
        self.doc["queues"]["suggested"][0]["repo"] = None
        off = self.run_view(f"R.off = cmd('item.build').when({{ id: '{item}' }});", search="?show=suggested", answers=answers)
        self.assertEqual(off["R"]["off"], "the task is no longer listed")

    def test_build_is_off_for_a_suggested_followup_and_names_the_edit(self):
        """Pack sd:8532. The operator's case: Build on a ready followup in the Queue was offered, then refused by
        build._item. The suggested row carries its kind, so Build is off before and after Details read it."""
        from sd_dashboard import tasks_screen
        from sd_db import today, workflow
        item = self.item("Answer the vendor", kind="followup", priority=2, repo=str(self.checkout))
        workflow.change_status(self.connection, item, "ready", who="test")
        row = next(r for r in today.suggested(self.connection, now=NOW) if r["id"] == item)
        self.assertEqual(row["kind"], "followup")
        self.doc["queues"]["rows"] = [{"queue": "ready", "id": item, "repo": "~/repos/example/system", "title": "Answer the vendor",
                                       "status": "ready", "detail": "P2", "since": NOW}] + self.READY
        self.doc["queues"]["suggested"] = [{**r, "kind": "followup" if r["id"] == item else "task"}
                                           for r in as_suggested(self.doc["queues"]["rows"])]
        answers = {f"/api/tasks/{item}": [200, tasks_screen.details(self.connection, item, now=NOW)]}
        why = "a followup is the operator's step: no build takes it"  # sd:12010
        unread = self.run_view(f"R.off = cmd('item.build').when({{ id: '{item}' }});", search="?show=suggested", answers=answers)
        self.assertEqual(unread["R"]["off"], why)
        read = self.run_view(self.PICK.replace("ID", str(item)) + f" R.off = cmd('item.build').when(C.get('{item}'));",
                             search="?show=suggested", answers=answers)
        self.assertEqual(read["R"]["off"], why)

    # pack sd:7334: a planned or an unscheduled suggested row offers its next status before its Details are read, as a
    # Tasks list row does: its task is the /api/tasks row, read while Suggested shows, not only once Details open.
    def test_a_planned_and_an_unscheduled_suggestion_offer_their_next_status_unopened(self):
        from sd_dashboard import tasks_screen
        from sd_db import workflow
        planned = self.item("Due later", kind="task", priority=2, repo=str(self.checkout), due="2026-09-20")
        workflow.change_status(self.connection, planned, "in_progress", who="test", reason="test")
        loose = self.item("No date", kind="task", priority=1, repo=str(self.checkout))
        self.doc["queues"]["suggested"] = [
            {"id": planned, "repo": "~/repos/example/system", "title": "Due later", "status": "in_progress",
             "why": "planned", "due": "2026-09-20", "priority": 2},
            {"id": loose, "repo": "~/repos/example/system", "title": "No date", "status": "planning",
             "why": "unscheduled", "due": None, "priority": 1}]
        answers = {"/api/tasks": [200, tasks_screen.document(self.connection, now=NOW)]}
        def primary(n):
            return (f"(() => {{ const o = C.get('{n}'), on = REG.filter(c => c.on === o.type && (!c.when || c.when(o) === true));"
                    " return (on.find(c => c.primary && c.primary(o)) || {}).id; })()")
        out = self.run_view(f"open('system'); R.html = ELS.queue.html; R.planned = {primary(planned)}; R.loose = {primary(loose)};"
                            f" R.done = cmd('item.status.done').when({{ id: '{planned}' }});"
                            f" R.ready = cmd('item.status.ready').when({{ id: '{loose}' }});",
                            search="?show=suggested", answers=answers)
        self.assertIn(f'data-type="suggested" data-item="{loose}"', out["R"]["html"])
        self.assertEqual([g for g in out["gets"] if g.startswith("/api/tasks/")], [], "no Details were read")
        self.assertEqual(out["R"]["done"], True)
        self.assertEqual(out["R"]["ready"], True)
        self.assertEqual(out["R"]["planned"], "item.status.done")
        self.assertEqual(out["R"]["loose"], "item.status.ready")
        # Turned on from off, Suggested reads the tasks; a tasks read that failed is said, not taken as no task.
        on = self.run_view("R.before = OUT.gets.slice(); press('suggested'); await flush(); await flush(); await flush();"
                           f" R.ready = cmd('item.status.ready').when({{ id: '{loose}' }});", answers=answers)
        self.assertIn("/api/tasks", on["R"]["before"], "off, the view reads tasks for All items' count (pack sd:8127)")
        self.assertEqual(on["R"]["ready"], True)
        failed = self.run_view("R.note = ELS['queue-note'].textContent;", search="?show=suggested",
                               answers={"/api/tasks": [500, {"error": "tasks down"}]})
        self.assertIn("Suggested items' and parked tasks not read", failed["R"]["note"])

    # pack sd:7271 (#40961): All items adds the repo's other open items, read from /api/tasks (always, pack sd:8127). Each
    # is an item row as a suggested one is, and its act is the one Tasks' list row offers: the move to its next status.
    def open_items(self):
        from sd_dashboard import tasks_screen
        from sd_db import workflow
        made = {}
        for title, status in (("Held up", "blocked"), ("Half done", "in_progress"), ("Finished", "done")):
            made[status] = self.item(title, kind="task", priority=2, repo=str(self.checkout))
            workflow.change_status(self.connection, made[status], status, who="test", reason="test")
        answers = {"/api/tasks": [200, tasks_screen.document(self.connection, now=NOW)]}
        for n in made.values():
            answers[f"/api/tasks/{n}"] = [200, tasks_screen.details(self.connection, n, now=NOW)]
        return made, answers

    def test_all_items_adds_the_repos_other_open_items_read_from_tasks(self):
        made, answers = self.open_items()
        out = self.run_view("R.before = OUT.gets.slice(); press('open'); await flush(); await flush(); open('system');"
                            " R.kids = kids(); R.html = ELS.queue.html; R.filters = ELS['queue-filters'].html;", answers=answers)
        self.assertIn("/api/tasks", out["R"]["before"], "off, the view reads tasks for the count (pack sd:8127)")
        self.assertEqual(out["urls"], [{"show": "open"}])
        self.assertIn('data-f="qshow" data-v="open" aria-pressed="true"', out["R"]["filters"])
        self.assertIn("All items", out["R"]["filters"])
        for status in ("blocked", "in_progress"):
            n = made[status]
            self.assertIn(f'data-type="open" data-item="{n}" data-id="{n}" aria-selected=', out["R"]["html"])
        self.assertNotIn("Finished", out["R"]["html"], "a done item is not open")
        self.assertIn("open", out["R"]["kids"])
        kept = self.run_view("open('system'); R.kids = kids();", search="?show=open", answers=answers)
        self.assertIn("open", kept["R"]["kids"])

    def test_all_items_leaves_ideas_out_they_live_on_writing(self):
        """pack sd:7699: an idea of any idea kind is no Queue row, with a repo or without; a task still is."""
        from sd_dashboard import tasks_screen
        made = {kind: self.item(f"A {kind}", kind=kind, priority=2, repo=str(self.checkout))
                for kind in ("task", "idea")}
        loose = {kind: self.item(f"Loose {kind}", kind=kind, priority=2) for kind in ("idea",)}
        answers = {"/api/tasks": [200, tasks_screen.document(self.connection, now=NOW)]}
        out = self.run_view("R.repos = repos(); open('system'); R.html = ELS.queue.html; open(''); R.none = ELS.queue.html;",
                            search="?show=open", answers=answers)
        self.assertIn(f'data-type="open" data-item="{made["task"]}"', out["R"]["html"], "a task is a Queue row")
        for kind in ("idea",):
            self.assertNotIn(f'data-type="open" data-item="{made[kind]}"', out["R"]["html"], f"a {kind} lives on Writing")
        for n in loose.values():
            self.assertNotIn(f'data-type="open" data-item="{n}"', out["R"]["none"], "an idea with no repo is no row")
        self.assertEqual([r for r in out["R"]["repos"] if r.startswith(":")], [], "no Unassociated group")

    def test_an_open_row_selects_into_task_details_and_offers_its_next_status_move(self):
        made, answers = self.open_items()
        for status, move in (("blocked", "item.status.ready"), ("in_progress", "item.status.done")):
            n = made[status]
            out = self.run_view(self.PICK.replace("ID", str(n))
                                + f" const o = C.get('{n}'), on = REG.filter(c => c.on === o.type && (!c.when || c.when(o) === true));"
                                " R.primary = (on.find(c => c.primary && c.primary(o)) || {}).id;",
                                search="?show=open", answers=answers)
            self.assertIn(f'<i data-acts="{n}"></i>', out["R"]["html"], "the row's act cell draws its commands")
            self.assertEqual(out["R"]["row"], f"?show=open&row={n}")
            self.assertIn(f"/api/tasks/{n}", out["gets"])
            self.assertIn('id="det-status"', out["R"]["details"])
            self.assertEqual(out["R"]["primary"], move, status)

    # pack sd:7251: a read that stops listing a lane entry or an open item retires its command object, as the reader
    # retires a Needs you row: it becomes 'not listed', so no row menu or Details bar runs on it.
    def test_a_read_that_drops_an_entry_or_an_open_row_retires_its_commands(self):
        made, answers = self.open_items()
        n, gone, kept = made["blocked"], f"entry:{self.checkout}:9", f"entry:{self.checkout}:12"
        out = self.run_view(f"press('open'); await flush(); await flush(); R.before = [C.get('{gone}').type, C.get('{n}').type];"
                            " const L = QDOCS['/api/queue'][1].lanes[0]; L.rows = L.rows.filter(r => r.item !== 9);"
                            " refresh(); await flush(); await flush(); await flush();"
                            f" R.entry = [C.get('{gone}').type, C.get('{kept}').type];"
                            f" press('open'); await flush(); await flush(); R.open = C.get('{n}').type;", answers=answers)
        self.assertEqual(out["R"]["before"], ["entry", "item"])
        self.assertEqual(out["R"]["entry"], ["not listed", "entry"])
        self.assertEqual(out["R"]["open"], "not listed")

    # pack sd:7251: a filter's count counts its rows in every repo, also a repo that shows only while the filter is on.
    def test_each_filter_counts_the_rows_of_repos_it_would_add(self):
        from sd_dashboard import tasks_screen
        out = self.run_view("R.filters = ELS['queue-filters'].html;",
                            answers={"/api/tasks": [200, tasks_screen.document(self.connection, now=NOW)]})
        counts = dict(re.findall(r'data-v="(\w+)" aria-pressed="false">[^<]+<span class="n">(\d+)</span>', out["R"]["filters"]))
        self.assertEqual(counts, {"suggested": "5", "advisory": "0", "open": "0", "ended": "3", "parked": "0"})

    # pack sd:8127: with All items off, its tile still counts the open items it would show; its rows stay hidden, and a
    # failed tasks read shows no count rather than 0.
    def test_all_items_off_counts_its_open_items_on_the_tile(self):
        made, answers = self.open_items()
        out = self.run_view("open('system'); R.kids = kids(); R.filters = ELS['queue-filters'].html;", answers=answers)
        counts = dict(re.findall(r'data-v="(\w+)" aria-pressed="false">[^<]+<span class="n">(\d+)</span>', out["R"]["filters"]))
        self.assertEqual(counts.get("open"), "2", "blocked and in progress count; done does not")
        self.assertNotIn("open", out["R"]["kids"])
        failed = self.run_view("R.filters = ELS['queue-filters'].html;", answers={"/api/tasks": [500, {"error": "tasks down"}]})
        self.assertRegex(failed["R"]["filters"], r'data-v="open" aria-pressed="false">All items</button>')

    def test_all_items_counts_no_open_item_another_box_holds(self):
        """sd:12787 review: the All items count left out PR waits and lane entries only, so an open item a queued
        build holds counted there while its row was the build's working row alone."""
        made, answers = self.open_items()
        n = made["in_progress"]
        runner = {"live": self.RUNNER["live"] + [{**self.RUNNER["live"][1], "id": 837, "item": n, "role": "author",
                                                  "repo": str(self.checkout)}]}
        answers["/api/queue/runner"] = [200, runner]
        out = self.run_view("R.filters = ELS['queue-filters'].html; press('open'); await flush(); await flush();"
                            " open('system'); R.html = ELS.queue.html;", answers=answers)
        counts = dict(re.findall(r'data-v="(\w+)" aria-pressed="false">[^<]+<span class="n">(\d+)</span>', out["R"]["filters"]))
        self.assertEqual(counts.get("open"), "1", "the blocked item; the in-progress one is its build's row")
        self.assertNotIn(f'data-type="open" data-item="{n}"', out["R"]["html"])

    # pack sd:7251 (#41066): with Suggested off, All items shows the ready items Suggested would; on, each shows once.
    def test_all_items_alone_shows_the_ready_items_suggested_holds(self):
        from sd_dashboard import tasks_screen
        item, answers = self.suggested()
        answers["/api/tasks"] = [200, tasks_screen.document(self.connection, now=NOW)]
        out = self.run_view("open('system'); R.alone = ELS.queue.html; press('suggested'); await flush(); await flush();"
                            " R.both = ELS.queue.html;", search="?show=open", answers=answers)
        self.assertIn(f'data-type="open" data-item="{item}"', out["R"]["alone"])
        self.assertIn(f'data-type="suggested" data-item="{item}"', out["R"]["both"])
        self.assertNotIn(f'data-type="open" data-item="{item}"', out["R"]["both"])

    # pack sd:7251 (#41066): a task selected once keeps its read row; a later read at another revision replaces it, so
    # its actions follow the fresh status, not the one it had when it was selected.
    def test_an_open_row_selected_before_acts_on_the_fresh_row_after_a_read(self):
        from sd_dashboard import tasks_screen
        from sd_db import workflow
        made, answers = self.open_items()
        n = made["blocked"]
        workflow.change_status(self.connection, n, "in_progress", who="test", reason="test")
        moved = tasks_screen.document(self.connection, now=NOW)
        click = "ELS.queue.listeners.click[0]({ target: { closest: s => s === 'tr[data-id]' ? { dataset: { id: 'ID' } } : null } }); await flush(); await flush();"
        primary = (f"(() => {{ const o = C.get('{n}'), on = REG.filter(c => c.on === o.type && (!c.when || c.when(o) === true));"
                   " return (on.find(c => c.primary && c.primary(o)) || {}).id; })()")
        out = self.run_view(f"open('system'); {click.replace('ID', str(n))} R.before = {primary}; {click.replace('ID', 'live:40')}"
                            f" QDOCS['/api/tasks'] = [200, {json.dumps(moved)}]; refresh(); await flush(); await flush(); await flush();"
                            f" R.after = {primary};", search="?show=open", answers=answers)
        self.assertEqual(out["R"]["before"], "item.status.ready")
        self.assertEqual(out["R"]["after"], "item.status.done")

    def test_a_next_row_moves_with_the_lanes_revision(self):
        out = self.run_view(f"open('system'); act('button[data-act]', {{ repo: {json.dumps(str(self.checkout))}, item: '12', act: 'up' }});"
                            " await flush(); await flush(); R.said = ELS['queue-said'].textContent;")
        revision = queue_screen.document(self.connection, now=NOW)["lanes"][0]["revision"]
        self.assertEqual([p[:2] for p in out["posts"]], [["/api/queue/move", {"repo": str(self.checkout), "item": 12,
                                                                               "action": "up", "revision": revision}]])
        self.assertIn("sd:12 moved up.", out["R"]["said"])

    def confirmed(self, act, item, answer, **data):
        fields = json.dumps({"repo": str(self.checkout), "item": str(item), "act": act, **data})
        return self.run_view(f"window.shell.confirm = a => {{ OUT.asked = a; return Promise.resolve({json.dumps(answer)}); }};\n"
                             f"open('system'); act('button[data-act]', {fields}); await flush(); await flush();"
                             " R.said = ELS['queue-said'].textContent;")

    def test_cancel_release_and_approve_ask_first_and_a_kept_one_posts_nothing(self):
        claim = queue_screen.document(self.connection, now=NOW)["lanes"][0]["rows"][0]["claim"]
        for act, item, data, cli in (("cancel", 9, {}, f"sd-ship -C '{self.checkout}' lane cancel 9"),
                                     ("reclaim", 3, {"claim": claim}, f"sd-ship -C '{self.checkout}' lane cancel 3 --expected-claim 'claim-token-3:merge'"),
                                     ("approve", 5, {"head": "5" * 40}, f"sd-ship -C '{self.checkout}' lane retry 5 --expected-head {'5' * 40} --manual")):
            with self.subTest(act=act):
                kept = self.confirmed(act, item, False, **data)
                self.assertEqual((kept["asked"]["cli"], kept["posts"]), (cli, []))
                done = self.confirmed(act, item, True, **data)
                self.assertEqual(done["posts"][0][1]["action"], act)

    def test_approve_of_an_entry_held_at_the_merge_names_the_head_it_merges(self):
        """sd:15387: the dialog named the queued head; the command still sends it, as the lane compares that one."""
        self.list([{"item": 5, "title": "Held", "status": "failed", "step": "merge", "code": "approval_required",
                    "expected_head": "f" * 40, "head": "e" * 40, "reason": "it waits", "finished_at": NOW}])
        asked = self.confirmed("approve", 5, False, head="f" * 40)["asked"]
        self.assertIn(f"queued again at head {'e' * 12},", asked["body"])
        self.assertIn(f"--expected-head {'f' * 40} ", asked["cli"])

    def test_retry_and_requeue_run_at_once_with_the_head_the_row_showed(self):
        for act, item, head in (("retry", 4, "4" * 40), ("requeue", 1, "1" * 40)):
            with self.subTest(act=act):
                out = self.confirmed(act, item, False, head=head)
                self.assertNotIn("asked", out)
                self.assertEqual((out["posts"][0][1]["action"], out["posts"][0][1]["head"]), (act, head))

    #: Running now's lane entries as /api/now lists them, `entries` before the write or tick and `then` after it: sd:9
    #: waits in the lane, then a read no longer lists it. `NOWS` counts the reads.
    BAND = """const waits = id => ({ queue: 'lane', id, repo: '/srv/example/widgets', title: 'Item ' + id, status: 'pending', step: null, since: DOC0.now, detail: '-', place: 1 });
const lists = ids => ({ ...DOC0, builders: { error: '', rows: [] }, queues: { ...DOC0.queues, rows: ids.map(waits) } });
var NOW_IS = [200, lists([9, 12])], A_NOW = ANSWER, TICKS = []; setInterval = f => TICKS.push(f);
ANSWER = (p, b) => { if (p === '/api/queue/move') NOW_IS = [200, { ...lists([12]), now: '2026-09-06T12:00:09Z' }]; return p === '/api/now' ? NOW_IS : A_NOW(p, b); };
const band = () => [...ELS.running.html.matchAll(/<span class="id">sd:(\\d+)</g)].map(m => +m[1]);
"""
    MOVES = "await flush(); await flush(); await flush();"

    def lane_act(self, act, item):
        return (f"window.shell.confirm = () => Promise.resolve(true); open('system'); act('button[data-act]', "
                f"{{ repo: {json.dumps(str(self.checkout))}, item: '{item}', act: '{act}' }}); {self.MOVES}")

    def test_a_cancelled_entry_leaves_running_now_with_the_queues_read(self):
        """Lead review of sd:15983: the write read the Queue's documents again and not Running now's, so the band kept the
        entry the table had dropped. Each Queue read asks Running now's document too, and each document once."""
        out = self.run_view("R.before = band(); R.gets = OUT.gets.length; " + self.lane_act("cancel", 9)
                            + " R.after = band(); R.said = ELS['queue-said'].textContent; R.lamp = ELS['lamp-running'].val.html;",
                            before=self.BAND)
        self.assertEqual((out["R"]["before"], out["R"]["after"]), ([9, 12], [12]))
        self.assertIn("sd:9 cancelled.", out["R"]["said"])
        self.assertIn("<small>1 in lane", out["R"]["lamp"], "the tile counts what the band counts")
        self.assertEqual(sorted(out["gets"][out["R"]["gets"]:]),
                         ["/api/now", "/api/queue", "/api/queue/builds?show=all", "/api/queue/runner", "/api/tasks"])

    def test_running_now_follows_the_30_s_read_and_leaves_the_rest_of_today(self):
        """The timer's read moves the band and draws no Details and no Needs you row again."""
        out = self.run_view("window.shell.view.current = () => 'queue'; R.before = band(); NOW_IS = [200, lists([12, 14])];"
                            f" ELS.details.html = 'as typed'; ELS.rows.html = 'as read'; TICKS[0](); {self.MOVES}"
                            " R.after = band(); R.kept = [ELS.details.html, ELS.rows.html];"
                            f" NOW_IS = [500, {{ error: 'no answer' }}]; TICKS[0](); {self.MOVES} R.failed = ELS.running.html;"
                            " R.lamp = [ELS['lamp-running'].dataset.state, ELS['lamp-running'].val.html]; R.table = repos().length;"
                            f" NOW_IS = [200, lists([14])]; TICKS[0](); {self.MOVES} R.again = band();", before=self.BAND)["R"]
        self.assertEqual((out["before"], out["after"], out["again"]), ([9, 12], [12, 14], [14]))
        self.assertEqual(out["kept"], ["as typed", "as read"])
        # A timer's read that failed is said: the band keeps no entry it can no longer vouch for, and the table stays.
        self.assertIn("<b>Running now was not read:</b> no answer.", out["failed"])
        self.assertEqual(out["lamp"], ["unknown", '<span class="ph">not read</span>'])
        self.assertGreater(out["table"], 0)

    def test_an_answer_with_no_time_does_not_freeze_running_now(self):
        """The review of f023e5a69: the shell reads an unreadable 200 as {}. After a failed read that answer was kept,
        and no later document could replace one with no time. It is dropped, and the next good read draws. So is one
        whose time does not read: as text it sorts past every real time (sd:16005)."""
        for bad in ("{}", "{ ...lists([15]), now: 'unknown' }"):
            with self.subTest(answer=bad):
                out = self.run_view("window.shell.view.current = () => 'queue';"
                                    f" NOW_IS = [500, {{ error: 'no answer' }}]; TICKS[0](); {self.MOVES}"
                                    f" NOW_IS = [200, {bad}]; TICKS[0](); {self.MOVES} R.empty = ELS.running.html;"
                                    f" NOW_IS = [200, lists([14])]; TICKS[0](); {self.MOVES} R.again = band();", before=self.BAND)["R"]
                self.assertIn("<b>Running now was not read:</b> the answer could not be read.", out["empty"])
                self.assertEqual(out["again"], [14])

    def test_an_unreadable_answer_after_a_good_one_is_said(self):
        """Batch review of sd:15969: a 200 that is not JSON reads as {}, and the band kept the old entries as current; a
        JSON null threw, and the band was not drawn at all."""
        for bad in ("{}", "null"):
            with self.subTest(answer=bad):
                out = self.run_view(f"window.shell.view.current = () => 'queue'; R.before = band(); NOW_IS = [200, {bad}]; TICKS[0](); {self.MOVES}"
                                    " R.bad = ELS.running.html;", before=self.BAND)["R"]
                self.assertEqual(out["before"], [9, 12])
                self.assertIn("<b>Running now was not read:</b> the answer could not be read.", out["bad"])

    def test_a_timers_read_from_before_a_write_brings_nothing_back(self):
        """The 30 s read was out when the write landed, and answered after the write's own read: the older answer is
        dropped, for the band by the document's time and for the table by the read's number."""
        out = self.run_view("window.shell.view.current = () => 'queue'; const A2 = ANSWER, late = []; let hold = true;"
                            " const was = QDOCS['/api/queue'], old = NOW_IS;"
                            " ANSWER = (p, b) => hold && ['/api/now', '/api/queue'].includes(p) ? new Promise(ok => late.push(() => ok(p === '/api/now' ? old : was))) : A2(p, b);"
                            f" TICKS[0](); await flush(); hold = false; {self.gone(9)}" + self.lane_act("cancel", 9)
                            + " R.before = [band(), /sd:9\\b|#9\\b/.test(ELS.queue.html)];"
                            f" late.forEach(f => f()); {self.MOVES} R.after = [band(), /sd:9\\b|#9\\b/.test(ELS.queue.html)];", before=self.BAND)["R"]
        self.assertEqual((out["before"], out["after"]), ([[12], False], [[12], False]))

    def test_an_older_read_with_the_same_second_brings_nothing_back(self):
        """The review of round 3: the server stamps a document to the whole second, so the timer's read and the read
        after a write can carry one time. The older one answered last and drew its entry again; the later asked wins."""
        out = self.run_view("window.shell.view.current = () => 'queue'; const A2 = ANSWER, late = []; let hold = true;"
                            " const was = QDOCS['/api/queue'], old = NOW_IS;"
                            " ANSWER = (p, b) => { if (hold && ['/api/now', '/api/queue'].includes(p)) return new Promise(ok => late.push(() => ok(p === '/api/now' ? old : was)));"
                            " const r = A2(p, b); if (p === '/api/queue/move') NOW_IS = [200, lists([12])]; return r; };"
                            f" TICKS[0](); await flush(); hold = false; {self.gone(9)}" + self.lane_act("cancel", 9)
                            + " R.same = old[1].now === NOW_IS[1].now; R.before = band();"
                            f" late.forEach(f => f()); {self.MOVES} R.after = band();", before=self.BAND)["R"]
        self.assertTrue(out["same"])
        self.assertEqual((out["before"], out["after"]), ([12], [12]))

    #: From here on each read of `paths` waits until `answer()`; its answer is the one that stood when it was asked.
    HOLD = ("const A3 = ANSWER, waiting = []; const hold = paths => { ANSWER = (p, b) => paths.includes(p) ? new Promise(ok => {"
            " const was = A3(p, b); waiting.push(() => ok(was)); }) : A3(p, b); };"
            " const answer = async () => { waiting.splice(0).forEach(f => f()); " + MOVES + " };"
            " const listed = id => new RegExp('(sd:|#)' + id + '\\\\b').test(ELS.queue.html); ")

    def test_the_table_drops_a_cancelled_entry_before_running_now_is_read(self):
        """Lead ruling on sd:15983: /api/now takes seconds, so the table does not wait for it; the band follows."""
        out = self.run_view(self.HOLD + f"hold(['/api/now']); {self.gone(9)}" + self.lane_act("cancel", 9)
                            + " R.held = [band(), listed(9), ELS['queue-said'].textContent.includes('sd:9 cancelled.')];"
                              " await answer(); R.after = [band(), listed(9)];", before=self.BAND)["R"]
        self.assertEqual((out["held"], out["after"]), ([[9, 12], False, True], [[12], False]))

    def test_a_failed_write_is_said_before_running_now_is_read(self):
        out = self.run_view(self.HOLD + "hold(['/api/now']); " + self.lane_act("cancel", 9) + " R.said = ELS['queue-said'].textContent;",
                            before=self.BAND, answers={"/api/queue/move": [400, {"error": "sd:9 is running"}]})["R"]
        self.assertEqual(out["said"], "system: sd:9 not cancelled: sd:9 is running. The queue is unchanged.")

    def test_a_filter_press_draws_the_table_before_running_now_is_read(self):
        out = self.run_view(self.HOLD + f"open('system'); R.before = listed(9); hold(['/api/now']); {self.gone(9)} press('open'); {self.MOVES}"
                            " R.held = [repos().includes('system:true'), listed(9)];",
                            before=self.BAND)["R"]
        self.assertEqual((out["before"], out["held"]), (True, [True, False]))

    def test_running_now_draws_before_a_slower_queue_read_and_leaves_the_table(self):
        out = self.run_view(self.HOLD + "window.shell.view.current = () => 'queue'; open('system'); const drawn = ELS.queue.html;"
                            " hold(['/api/queue', '/api/queue/builds?show=all', '/api/queue/runner', '/api/tasks']);"
                            f" {self.gone(9)} NOW_IS = [200, lists([12])]; ELS.queue.html = 'as drawn'; TICKS[0](); {self.MOVES}"
                            " R.first = [band(), ELS.queue.html]; await answer(); R.then = [band(), listed(9), ELS.queue.html !== drawn];", before=self.BAND)["R"]
        self.assertEqual((out["first"], out["then"]), ([[12], "as drawn"], [[12], False, True]))

    def test_an_answer_from_before_a_failed_read_brings_nothing_back(self):
        """The timer's read was out when the write landed, the write's own read of Running now failed, and then the
        older one answered: the band stays not read, for the entry it lists has gone."""
        out = self.run_view(self.HOLD + "window.shell.view.current = () => 'queue'; hold(['/api/now']);"
                            f" TICKS[0](); {self.MOVES} hold([]); const A4 = ANSWER;"
                            " ANSWER = (p, b) => p === '/api/now' ? [500, { error: 'no answer' }] : A4(p, b);"
                            + self.lane_act("cancel", 9) + " R.failed = ELS.running.html; await answer(); R.after = ELS.running.html;",
                            before=self.BAND)["R"]
        self.assertIn("<b>Running now was not read:</b> no answer.", out["failed"])
        self.assertEqual(out["after"], out["failed"])

    def gone(self, item):
        """The lanes read without `item`, as the read after a cancel finds it."""
        doc = queue_screen.document(self.connection, now=NOW)
        for lane in doc["lanes"]:
            lane["rows"] = [row for row in lane["rows"] if row.get("item") != item]
        text = json.dumps(doc).replace(self.SYSTEM, str(self.checkout))
        return f"QDOCS['/api/queue'] = [200, {text}]; "

    def test_a_failed_write_is_said_and_reads_running_now_once(self):
        out = self.run_view("R.gets = OUT.gets.length; " + self.lane_act("cancel", 9) + " R.said = ELS['queue-said'].textContent;",
                            before=self.BAND, answers={"/api/queue/move": [400, {"error": "sd:9 is running"}]})
        self.assertEqual(out["R"]["said"], "system: sd:9 not cancelled: sd:9 is running. The queue is unchanged.")
        self.assertEqual(out["gets"][out["R"]["gets"]:].count("/api/now"), 1)

    def test_a_refused_write_says_so_and_names_the_repo(self):
        out = self.run_view(f"open('system'); act('button[data-act]', {{ repo: {json.dumps(str(self.checkout))}, item: '12', act: 'up' }});"
                            " await flush(); await flush(); R.said = ELS['queue-said'].textContent;",
                            answers={"/api/queue/move": [400, {"error": "sd:3 is running; the queue changes only between items"}]})
        self.assertEqual(out["R"]["said"], "system: sd:12 not moved up: sd:3 is running; the queue changes only between items."
                                           " The queue is unchanged.")

    def test_a_stale_write_reads_the_lane_again_and_says_a_press_acts_on_that_read(self):
        # pack sd:7315: Queue and Today say a 409 the same way: the page already read the lane again.
        out = self.run_view(f"open('system'); act('button[data-act]', {{ repo: {json.dumps(str(self.checkout))}, item: '12', act: 'up' }});"
                            " await flush(); await flush(); R.said = ELS['queue-said'].textContent;",
                            answers={"/api/queue/move": [409, {"error": "The queue changed since the page read it. Read it"
                                                                        " again, then retry.", "reload": True}]})
        self.assertRegex(out["R"]["said"], r"^system: sd:12 not moved up: The queue changed since the page read it\. "
                                           r"Read again at \d\d:\d\d; a press now acts on that read\.$")
        self.assertEqual(out["gets"].count("/api/queue"), 2)

    def test_a_stale_write_whose_read_again_failed_claims_no_fresh_read(self):
        # A 409, then a lane read that failed, or one that left this repo out, claims no read (review of pack sd:7315).
        lost = queue_screen.document(self.connection, now=NOW)
        lost = {**lost, "lanes": [x for x in lost["lanes"] if x["path"] != str(self.checkout)],
                "problems": [{"repo": str(self.checkout), "error": "database is locked"}]}
        for name, after in (("offline", [502, {"error": "offline"}]), ("left out", [200, lost])):
            with self.subTest(name):
                out = self.run_view("const A2 = ANSWER; let moved = false;"
                                    f" ANSWER = (p, b) => {{ if (p === '/api/queue/move') moved = true;"
                                    f" return moved && p === '/api/queue' ? {json.dumps(after)} : A2(p, b); }};"
                                    f"open('system'); act('button[data-act]', {{ repo: {json.dumps(str(self.checkout))}, item: '12', act: 'up' }});"
                                    " await flush(); await flush(); await flush(); R.said = ELS['queue-said'].textContent;",
                                    answers={"/api/queue/move": [409, {"error": "The queue changed since the page read it. Read it"
                                                                                " again, then retry.", "reload": True}]})
                self.assertEqual(out["R"]["said"], "system: sd:12 not moved up: The queue changed since the page read it."
                                                   " It was not read again: Read again tries it.")

    def test_a_build_run_cancel_asks_first_and_send_to_builder_asks_for_the_finding(self):
        out = self.run_view("window.shell.confirm = a => { OUT.asked = a; return Promise.resolve(true); };"
                            "window.shell.ask = a => { OUT.ask = a; return Promise.resolve({ yes: true, values: { finding: 'Fix the label' } }); };"
                            "act('button[data-build]', { build: 'cancel', run: 'r1' }); await flush(); await flush();"
                            "act('button[data-build]', { build: 'send', run: 'r0' }); await flush(); await flush();",
                            answers={"/api/builds/7/cancel": [200, {"ok": True}], "/api/queue/builds/retry": [200, {"run": "r0"}]})
        self.assertEqual(out["asked"]["cli"], f"sd builds cancel 7 --if-revision {'a' * 64}")
        self.assertEqual([field["name"] for field in out["ask"]["fields"]], ["finding"])
        self.assertEqual([p[:2] for p in out["posts"]], [["/api/builds/7/cancel", {"revision": "a" * 64}],
                                                         ["/api/queue/builds/retry", {"build": 5, "revision": "b" * 64,
                                                                                      "finding": "Fix the label"}]])

    def test_send_to_builder_on_a_run_parked_after_review_rounds_prefills_the_finding(self):
        """pack sd:9262: the box opens with the run's `prefill`, the last round's blockers and the class pass."""
        builds = json.loads(json.dumps(self.BUILDS))
        builds["recent"][0]["prefill"] = "a.py:1 the blocker\nClass pass: name it."
        out = self.run_view("window.shell.ask = a => { OUT.ask = a; return Promise.resolve({ yes: false }); };"
                            "act('button[data-build]', { build: 'send', run: 'r0' }); await flush(); await flush();",
                            answers={"/api/queue/builds?show=all": [200, builds]})
        field = out["ask"]["fields"][0]
        self.assertEqual((field["value"], field["multiline"]), ("a.py:1 the blocker\nClass pass: name it.", True))
        self.assertEqual(out["posts"], [])

    def test_a_blocked_build_is_a_blocked_row_with_its_reason_retry_and_cancel(self):
        """system sd:8651: `sd today` listed blocked builds the Queue view drew no row for. Each is a blocked
        row with its reason; Retry posts its bundle lead's retry, Cancel asks first, and an off control says why."""
        def blocked(n, lead, retry):
            return {"id": n, "item": n, "title": f"Built {n}", "repo": "/repos/alpha", "lead": lead, "since": NOW,
                    "why": f"build run r{lead} enqueued no commit with a `Closes: sd:{n}` trailer",
                    "cancel": {"build": n, "revision": "d" * 64, "allowed": True, "reason": ""},
                    "retry": {"build": lead, "revision": "e" * 64, "bundle": "blocked", **retry}}
        runner = {**self.RUNNER, "blocked": [blocked(572, 571, {"allowed": True, "reason": ""}),
                                             blocked(725, 725, {"allowed": False, "reason": "it never ran"})]}
        out = self.run_view("open('alpha'); R.html = ELS.queue.html; R.kids = kids();"
                            "window.shell.confirm = a => { OUT.asked = a; return Promise.resolve(true); };"
                            "act('button[data-asg]', { asg: 'retry', id: '572' }); await flush(); await flush();"
                            "act('button[data-asg]', { asg: 'cancel', id: '725' }); await flush(); await flush();",
                            answers={"/api/queue/runner": [200, runner], "/api/builds/725/cancel": [200, {"ok": True}],
                                     "/api/queue/builds/retry": [200, {"run": "r571", "queued": []}]})
        html = out["R"]["html"]
        rows = dict(re.findall(r'<tr class="child" data-type="blocked" data-asg-row="(\d+)">(.*?)</tr>', html, re.S))
        self.assertEqual(sorted(rows), ["572", "725"])
        self.assertIn("<b>blocked build</b> · build 572 of bundle 571 · build run r571 enqueued no commit", rows["572"])
        self.assertIn('data-asg="retry" data-id="572"', rows["572"])
        self.assertRegex(rows["725"], r'data-asg="retry" data-id="725"[^>]* disabled title="it never ran"')
        self.assertIn('data-asg="cancel" data-id="725"', rows["725"])
        self.assertIn(", 2 blocked,", html)
        self.assertEqual(out["asked"]["cli"], f"sd builds cancel 725 --if-revision {'d' * 64}")
        self.assertEqual([p[:2] for p in out["posts"]], [["/api/queue/builds/retry", {"build": 571, "revision": "e" * 64}],
                                                         ["/api/builds/725/cancel", {"revision": "d" * 64}]])

    def test_a_blocked_cancel_confirm_names_what_else_it_ends(self):
        """sd:11049, review of build/sd-2363: a blocked lead's cancel ends its blocked members, and the confirm said
        only that this build ends. It names each member's item; a member's own cancel says it leaves its
        bundle and names the lead's cancel, which releases the whole bundle."""
        def blocked(n, lead, members):
            return {"id": n, "item": n, "title": f"Built {n}", "repo": "/repos/alpha", "lead": lead, "since": NOW,
                    "why": "a blocker",
                    "cancel": {"build": n, "revision": "d" * 64, "allowed": True, "reason": "", "members": members},
                    "retry": {"build": lead, "revision": "e" * 64, "bundle": "blocked", "allowed": True, "reason": ""}}
        runner = {**self.RUNNER, "blocked": [blocked(571, 571, [572, 573]), blocked(572, 571, []),
                                             blocked(725, 725, [])]}
        asked = {}
        for ident in (571, 572, 725):
            out = self.run_view("open('alpha');"
                                "window.shell.confirm = a => { OUT.asked = a; return Promise.resolve(false); };"
                                f"act('button[data-asg]', {{ asg: 'cancel', id: '{ident}' }}); await flush(); await flush();",
                                answers={"/api/queue/runner": [200, runner]})
            asked[ident] = out["asked"]["body"]
            self.assertEqual(out["posts"], [])
        self.assertIn("It also cancels its 2 blocked members: sd:572, sd:573.", asked[571])
        self.assertIn("leaves bundle 571", asked[572])
        self.assertIn("Cancel build 571 instead to release the whole bundle", asked[572])
        for text in (asked[572], asked[725]):
            self.assertNotIn("also cancels", text)
        self.assertNotIn("leaves bundle", asked[725])

    NEXT = "Run `sd-ship adjudicate --item 14` to print each blocking finding in full; fix them."

    def conflicted(self):
        """Item 14 failed prepare on a merge conflict, not a review: Retry stays, as main may have fixed it."""
        return self.failed(answer=json.dumps({"ok": False, "workflow": {"blocker": {"code": "merge_conflict", "retryable": False},
                                                                          "next_action": self.NEXT}}))

    def test_a_failed_entry_at_an_unchanged_head_says_retry_repeats_it_and_retry_asks_first(self):
        """pack sd:8584: Retry on a head no commit moved repeated a failure silently; the row and the press say so."""
        self.conflicted()
        out = self.run_view("open('system'); R.html = ELS.queue.html;")
        self.assertIn("head unchanged since this failure: Retry repeats it unless the failure was transient", out["R"]["html"])
        self.assertIn(f"merge_conflict, not retryable · next: {self.NEXT}", out["R"]["html"])
        kept = self.confirmed("retry", 14, False, head=self.merged)
        self.assertEqual(kept["posts"], [])
        self.assertEqual(kept["asked"]["ok"], "Retry anyway")
        self.assertIn("No commit moved the head since this failure", kept["asked"]["body"])
        self.assertIn("The lane marks merge_conflict as not retryable", kept["asked"]["body"])
        self.assertIn(self.NEXT, kept["asked"]["body"])
        done = self.confirmed("retry", 14, True, head=self.merged)
        self.assertEqual((done["posts"][0][1]["action"], done["posts"][0][1]["head"]), ("retry", self.merged))

    SAME = "same code, same review: send it to the builder"

    def test_a_review_blocked_entry_offers_send_to_builder_and_reject_beside_a_warned_retry(self):
        """sd:9966: Retry on mws sd:9214 re-ran prepare at an unchanged head and failed the same way. The page
        cannot tell whether the default branch moved (lane review), so Retry stays on, asks first and warns."""
        self.failed()
        html = self.run_view("open('system'); R.html = ELS.queue.html;")["R"]["html"]
        row = re.search(r'<tr class="child"[^>]*data-id="entry:[^"]*:14"[^>]*>([\s\S]*?)</tr>', html)[1]
        self.assertRegex(row, r'data-act="retry" data-item="14"[^>]*data-head="' + self.merged + '"[^>]*>Retry…<')
        self.assertNotRegex(row, r'<button[^>]*disabled[^>]*>Retry</button>')
        self.assertRegex(row, r'data-act="reject" data-item="14"[^>]*data-head="' + self.merged + '"[^>]*>Reject and enqueue…<')
        self.assertRegex(row, r'data-act="fix" data-item="14"[^>]*>Send to builder…<')

    def test_a_review_that_holds_dispositions_keeps_retry_and_offers_no_reject(self):
        """sd:9966 round 8: Reject recorded the rebuttal and queueing failed, or the operator adjudicated through
        the CLI; the entry still reads review_blocking, and `lane retry` reuses the dispositions, so Retry stays."""
        for env in ({"QUEUE_RECORDED": "7"}, {"QUEUE_OLD_TEMPLATE": ""}):
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                self.failed()
                html = self.run_view("open('system'); R.html = ELS.queue.html;")["R"]["html"]
                row = re.search(r'<tr class="child"[^>]*data-id="entry:[^"]*:14"[^>]*>([\s\S]*?)</tr>', html)[1]
                self.assertRegex(row, r'data-act="retry" data-item="14"[^>]*data-head="' + self.merged + '"')
                self.assertNotIn(self.SAME, row)
                self.assertNotIn('data-act="reject"', row)

    def test_a_retryable_failure_keeps_retry_and_offers_no_reject(self):
        self.failed(answer=json.dumps({"ok": False, "workflow": {"blocker": {"code": "hub_unavailable", "retryable": True}}}))
        html = self.run_view("open('system'); R.html = ELS.queue.html;")["R"]["html"]
        self.assertRegex(html, r'data-act="retry" data-item="14"')
        self.assertNotIn('data-act="reject"', html)
        self.assertRegex(html, r'data-act="fix" data-item="14"[^>]*>Fix…<')

    def reject_press(self, answer):
        fields = json.dumps({"repo": str(self.checkout), "item": "14", "act": "reject", "head": self.merged})
        return self.run_view(f"window.shell.ask = a => {{ OUT.asked = a; return Promise.resolve({json.dumps(answer)}); }};"
                             f"open('system'); act('button[data-act]', {fields}); await flush(); await flush();"
                             " R.said = ELS['queue-said'].textContent;")

    def test_reject_asks_for_a_reason_then_posts_it_with_the_head(self):
        self.failed()
        reason = "a.py:1 reads the value the finding says is missing"
        out = self.reject_press({"yes": True, "values": {"reason": f"  {reason}\n"}})
        self.assertEqual(out["asked"]["ok"], "Reject and enqueue")
        # sd:10246: the CLI line records the rebuttal first; `lane retry` alone meets the same review again.
        self.assertIn(f"-C '{self.checkout}' adjudicate --item 14 --expected-head {self.merged} --json --dispositions-file ",
                      out["asked"]["cli"])
        self.assertLess(out["asked"]["cli"].index("adjudicate"), out["asked"]["cli"].index("lane retry"))
        self.assertIn(f"lane retry 14 --expected-head {self.merged}", out["asked"]["cli"])
        posted = [p[1] for p in out["posts"] if p[0] == "/api/queue/move"]
        self.assertEqual([(p["action"], p["item"], p["head"], p["reason"], p["review"]) for p in posted],
                         [("reject", 14, self.merged, reason, self.failed()["review"])])
        self.assertIn("sd:14 rebutted and queued again", out["R"]["said"])

    def test_a_retry_that_fails_after_the_rebuttal_reads_as_rebutted_not_queued(self):
        """sd:9966 review round 3: the server recorded the rebuttal, then lane retry failed; the page says the
        rebuttal stands, not that nothing was done."""
        self.failed()
        kept = f"moved. {queue_screen.KEPT}"
        for status, said in ((409, "sd:14 rebutted, not queued again"),
                             (502, "sd:14 rebutted; not known whether it was queued again")):
            with self.subTest(status=status):
                fields = json.dumps({"repo": str(self.checkout), "item": "14", "act": "reject", "head": self.merged})
                out = self.run_view(
                    "window.shell.ask = a => Promise.resolve({ yes: true, values: { reason: 'a.py:1 holds' } });"
                    f"open('system'); act('button[data-act]', {fields}); await flush(); await flush();"
                    " R.said = ELS['queue-said'].textContent;",
                    answers={"/api/queue/move": [status, {"error": kept, "rebutted": True}]})
                self.assertIn(said, out["R"]["said"])
                self.assertIn("rebuttal is recorded", out["R"]["said"])
                self.assertNotIn("not rebutted", out["R"]["said"])

    def test_reject_shows_every_finding_it_rebuts_before_the_reason(self):
        """sd:9966 review round 6: the dialog names each finding the reason rebuts, whole, not the first five."""
        self.enterContext(mock.patch.dict(os.environ, SIX_LIVE))
        six = [{"severity": "high", "path": f"b{n}.py", "line": n, "summary": "cut", "text": f"finding {n} whole"}
               for n in range(1, 7)]
        self.failed(answer=json.dumps({"ok": False, "workflow": {"blocker": {"code": "review_blocking"}},
                                       "reviewed_head": self.merged, "finding_digests": SIX_DIGESTS, "findings": six}))
        body = self.reject_press({"yes": False})["asked"]["body"]
        for n in range(1, 7):
            self.assertIn(f'"summary": "finding {n} whole"', body)
        self.assertIn("6 blocking findings", body)

    def test_reject_shows_each_findings_evidence_and_sites_before_the_reason(self):
        """sd:9966 review: the dialog names what each blocker cites, so the reason answers it."""
        self.enterContext(mock.patch.dict(os.environ, {"QUEUE_RAW": TheMove.CITED}))
        self.failed()
        body = self.reject_press({"yes": False})["asked"]["body"]
        self.assertIn('"evidence": "a.py:1 reads <b>x</b> unset"', body)
        self.assertIn('"instances": ["a.py:1", "b.py:9"]', body)

    def test_reject_is_off_on_a_row_whose_log_names_no_review(self):
        self.failed(answer=json.dumps({"ok": False, "workflow": {"blocker": {"code": "review_blocking"}}}))
        html = self.run_view("open('system'); R.html = ELS.queue.html;")["R"]["html"]
        self.assertRegex(html, r'data-act="reject" data-item="14"[^>]*disabled title="no review to rebut here')

    def test_a_kept_or_empty_reject_posts_nothing(self):
        self.failed()
        for answer in ({"yes": False}, {"yes": True, "values": {"reason": "  "}}):
            with self.subTest(answer=answer):
                self.assertEqual(self.reject_press(answer)["posts"], [])

    def test_the_palette_retry_on_a_review_blocked_entry_asks_first_and_warns(self):
        self.failed()
        out = self.run_view("open('system'); const c = REG.find(x => x.id === 'today.lane.retry');"
                            f" const o = {{ head: {json.dumps(self.merged)}, failure: {{ code: 'review_blocking' }}, held: false }};"
                            " R.on = c.when(o); R.ask = c.askFirst(o); R.said = c.consequence(o);")
        self.assertEqual((out["R"]["on"], out["R"]["ask"]), (True, True))
        self.assertIn(self.SAME, out["R"]["said"])

    def test_a_failed_entry_whose_worktree_moved_says_retry_is_refused(self):
        self.failed()
        git(self.checkout, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "--allow-empty",
            "-m", "the builder's fix")
        out = self.run_view("open('system'); R.html = ELS.queue.html;")
        self.assertIn("the worktree moved past this head: enqueue the new head; Retry is refused", out["R"]["html"])

    def fix_doc(self, fix):
        self.failed()
        doc = queue_screen.document(self.connection, now=NOW)
        next(row for row in doc["lanes"][0]["rows"] if row.get("item") == 14)["fix"] = fix
        return doc

    def test_fix_on_a_failed_entry_asks_with_the_lanes_finding_and_sends_it_to_the_builder(self):
        doc = self.fix_doc({"allowed": True, "reason": "", "build": 832, "revision": "c" * 64, "run": "r9"})
        out = self.run_view("window.shell.ask = a => { OUT.ask = a; return Promise.resolve({ yes: true, values: { finding: a.fields[0].value } }); };"
                            f"open('system'); act('button[data-act]', {{ repo: {json.dumps(str(self.checkout))}, item: '14', act: 'fix' }});"
                            " await flush(); await flush(); R.said = ELS['queue-said'].textContent;",
                            answers={"/api/queue": [200, doc], "/api/queue/builds/retry": [200, {"run": "r9", "queued": []}]})
        finding = out["ask"]["fields"][0]["value"]
        self.assertEqual(finding, f"The lane's prepare failed at head {self.merged[:12]}: local review blocking: 1/1 completed. "
                                  f"The lane says next: {self.NEXT} Prepare log: {self.lane}/logs/prepare-14-20260906T100000.log")
        # Round 2: the press names the lane_failed run it read, so the server takes Fix's path or refuses.
        self.assertEqual([p[:2] for p in out["posts"]], [["/api/queue/builds/retry", {"build": 832, "revision": "c" * 64,
                                                                                      "finding": finding, "run": "r9"}]])
        self.assertIn("system: sd:14 sent to its builder with the lane's finding", out["R"]["said"])

    FIXED = {"allowed": True, "reason": "", "build": 832, "revision": "c" * 64, "run": "r9"}

    def fix_press(self, fix, answer, item=14, ask=True):
        """pack sd:9705: press Fix on item `item`; R.busy is the row while the post runs, R.row the row after."""
        doc = self.fix_doc(fix)
        yes = "{ yes: true, values: { finding: a.fields[0].value } }" if ask else "{ yes: false }"
        row = (r'const ROW = () => { const m = ELS.queue.html.match(/<tr class="child"[^>]*data-id="entry:[^"]*:14"'
               r'[^>]*>([\s\S]*?)<\/tr>/); return m ? m[1] : null; };')
        return self.run_view(f"{row} window.shell.ask = a => Promise.resolve({yes});"
                             " const P0 = window.shell.post; window.shell.post = (p, b) => { R.busy = ROW(); return P0(p, b); };"
                             f"open('system'); act('button[data-act]', {{ repo: {json.dumps(str(self.checkout))}, item: '{item}', act: 'fix' }});"
                             " await flush(); await flush(); await flush(); R.row = ROW(); R.said = ELS['queue-said'].textContent;",
                             answers={"/api/queue": [200, doc], "/api/queue/builds/retry": answer})

    def test_fix_shows_busy_then_sent_on_the_row_itself(self):
        out = self.fix_press(self.FIXED, [200, {"run": "r9", "queued": [{"id": 832, "item": 14, "status": "queued"}]}])
        self.assertIn("sending to its builder", out["R"]["busy"])
        self.assertRegex(out["R"]["busy"], r'data-act="fix"[^>]* disabled')
        self.assertIn("sent to builder; build #832 queued", out["R"]["row"])

    def test_fix_feedback_leaves_a_later_failure_of_the_item(self):
        """pack sd:9863: the word is the failed head's; the builder's new head that fails again shows none."""
        doc = self.fix_doc(self.FIXED)
        row = (r'const ROW = () => { const m = ELS.queue.html.match(/<tr class="child"[^>]*data-id="entry:[^"]*:14"'
               r'[^>]*>([\s\S]*?)<\/tr>/); return m ? m[1] : null; };')
        out = self.run_view(f"{row} window.shell.ask = a => Promise.resolve({{ yes: true, values: {{ finding: 'f' }} }});"
                            "window.shell.view.current = () => 'queue';"
                            f"open('system'); act('button[data-act]', {{ repo: {json.dumps(str(self.checkout))}, item: '14', act: 'fix' }});"
                            " await flush(); await flush(); await flush(); R.sent = ROW();"
                            " QDOCS['/api/queue'][1].lanes[0].rows.find(r => r.item === 14).head = 'f'.repeat(40);"
                            " await window.PAGE_AGAIN.run(); await flush(); await flush(); R.again = ROW();",
                            answers={"/api/queue": [200, doc],
                                     "/api/queue/builds/retry": [200, {"run": "r9", "queued": []}]})
        self.assertIn("sent to builder; build #832 queued", out["R"]["sent"])
        self.assertNotIn("sent to builder", out["R"]["again"])

    def test_fix_refused_says_why_on_the_row(self):
        out = self.fix_press(self.FIXED, [409, {"error": "Fix refused: build run r9 is not the latest run"}])
        self.assertIn("not sent: Fix refused: build run r9 is not the latest run", out["R"]["row"])

    def test_fix_not_allowed_says_why_on_the_row(self):
        out = self.fix_press({**self.FIXED, "allowed": False, "reason": "its build run still runs"}, None, ask=False)
        self.assertEqual(out["posts"], [])
        self.assertIn("not sent: its build run still runs", out["R"]["row"])

    def test_fix_on_a_row_no_longer_blocked_says_why(self):
        out = self.fix_press(self.FIXED, None, item=99, ask=False)
        self.assertEqual(out["posts"], [])
        self.assertIn("sd:99 is not blocked in this read; nothing sent. Read again.", out["R"]["said"])

    def test_fix_on_a_merge_failure_sends_the_merge_log(self):
        """pack sd:8601: the finding names the log of the step that failed, never a prepare log that passed."""
        self.failed(step="merge", merge_log=f"{self.lane}/logs/merge-14.log")
        doc = queue_screen.document(self.connection, now=NOW)
        next(row for row in doc["lanes"][0]["rows"] if row.get("item") == 14)["fix"] = {
            "allowed": True, "reason": "", "build": 832, "revision": "c" * 64, "run": "r9"}
        out = self.run_view("window.shell.ask = a => { OUT.ask = a; return Promise.resolve({ yes: false }); };"
                            f"open('system'); act('button[data-act]', {{ repo: {json.dumps(str(self.checkout))}, item: '14', act: 'fix' }});"
                            " await flush(); await flush();", answers={"/api/queue": [200, doc]})
        finding = out["ask"]["fields"][0]["value"]
        self.assertTrue(finding.endswith(f"Merge log: {self.lane}/logs/merge-14.log"), finding)
        self.assertNotIn("Prepare log", finding)

    def test_a_handed_back_row_names_why_it_ended(self):
        why = "handed back to its builder by a conflict rebuild (build run r9); it was failed: conflict"
        self.list([{**e, "handed_back": {"run": "r9", "by": "build"}, "reason": why} if e["item"] == 1 else e
                   for e in self.entries()])
        out = self.run_view("open('system'); R.html = ELS.queue.html;", search="?show=ended")
        self.assertIn(f"head 111111111111 · {why}", out["R"]["html"])
        self.assertNotIn('data-act="requeue" data-item="1"', out["R"]["html"])

    def test_fix_is_off_with_its_reason_when_no_build_run_holds_the_branch(self):
        self.failed()
        out = self.run_view("open('system'); R.html = ELS.queue.html;")
        self.assertRegex(out["R"]["html"], r'data-act="fix" data-item="14"[^>]*disabled title="no build run holds branch main; '
                                           r'send the finding to the session that enqueued it"')

    def test_a_row_links_its_screenshots_and_an_entry_offers_adversarial_review(self):
        self.shot_entries()
        out = self.run_view("open('system'); R.html = ELS.queue.html; const c = REG.find(x => x.id === 'entry.adversarial-review');"
                            f" R.off = c.when(C.get('entry:{self.checkout}:5'));")
        self.assertIn('screenshots <a href="/lane-shots/system/lane/logs/shots-5-20260906T090000/home-dark-1440.png" '
                      'target="_blank" rel="noopener">home-dark-1440</a>', out["R"]["html"])
        self.assertIn("screenshots not drawn: shots: no Chrome found", out["R"]["html"])
        self.assertEqual(out["R"]["off"], "the lane recorded no worktree for this entry")

    def test_a_source_that_was_not_read_is_named_under_the_table(self):
        out = self.run_view("R.note = ELS['queue-note'].textContent; R.hidden = ELS['queue-note'].hidden;",
                            answers={"/api/queue/runner": [502, {"error": "down"}]})
        self.assertFalse(out["R"]["hidden"])
        self.assertIn("▨ Runner builds not read: down", out["R"]["note"])

    def test_the_view_reads_nothing_until_it_shows(self):
        out = self.run_page("R.html = ELS.queue.html || '';", after="")
        self.assertEqual(out["gets"], ["/api/now"])


# What Flow and Stages read that the table does not (today.js `queueView`): each row's cells, from a detached tbody the
# row's markup is put into, and the board's own elements. The stand-in parses that markup into a small tree with the calls
# the page makes on it: rows, cells, cloneNode, querySelectorAll, remove, before, after, textContent, dataset and style.
FLOW_DOM = r"""
const TEXT = { amp: '&', lt: '<', gt: '>', quot: '"', '#39': "'" };
function Tag(tag, attrs) {
  const n = { tag, attrs, kids: [], up: null, style: {}, dataset: {} };
  Object.keys(attrs).filter(k => k.startsWith('data-')).forEach(k => { n.dataset[k.slice(5).replace(/-(\w)/g, (_, c) => c.toUpperCase())] = attrs[k]; });
  const cls = (attrs.class || '').split(/\s+/).filter(Boolean), tags = () => n.kids.filter(k => typeof k !== 'string');
  const one = s => s === '*' || (s === 'button:not(.pick)' ? tag === 'button' && !cls.includes('pick') : s[0] === '.' ? cls.includes(s.slice(1))
    : s[0] === '[' ? s.slice(1, -1) in attrs : s === tag);
  n.all = () => tags().flatMap(k => [k, ...k.all()]);
  n.querySelectorAll = sel => n.all().filter(k => k.matches(sel));
  n.matches = sel => sel.split(',').some(s => one(s.trim()));
  n.remove = () => { n.up.kids.splice(n.up.kids.indexOf(n), 1); };
  n.before = t => { n.up.kids.splice(n.up.kids.indexOf(n), 0, t); };
  n.after = t => { n.up.kids.splice(n.up.kids.indexOf(n) + 1, 0, t); };
  n.cloneNode = () => { const c = Tag(tag, attrs); n.kids.forEach(k => { if (typeof k === 'string') return c.kids.push(k); const kc = k.cloneNode(); kc.up = c; c.kids.push(kc); }); return c; };
  Object.defineProperty(n, 'textContent', { get: () => n.kids.map(k => typeof k === 'string' ? k : k.textContent).join('') });
  Object.defineProperty(n, 'rows', { get: () => tags().filter(k => k.tag === 'tr') });
  Object.defineProperty(n, 'cells', { get: () => tags().filter(k => k.tag === 'td' || k.tag === 'th') });
  return n;
}
function parsed(markup) {
  const root = Tag('#root', {}); let at = root;
  for (const m of String(markup || '').matchAll(/<(\/?)([a-zA-Z][\w-]*)((?:"[^"]*"|[^>"])*)>|([^<]+)/g)) {
    if (m[4] !== undefined) { at.kids.push(m[4].replace(/&(amp|lt|gt|quot|#39);/g, (_, e) => TEXT[e])); continue; }
    if (m[1]) { at = at.up || at; continue; }
    const attrs = {}; for (const a of m[3].matchAll(/([\w-]+)(?:="([^"]*)")?/g)) attrs[a[1]] = (a[2] || '').replace(/&(amp|lt|gt|quot|#39);/g, (_, e) => TEXT[e]);
    const k = Tag(m[2].toLowerCase(), attrs); k.up = at; at.kids.push(k);
    if (!/\/\s*$/.test(m[3]) && !['br', 'input', 'img', 'hr'].includes(k.tag)) at = k;
  }
  return root;
}
{ const make = document.createElement;
  document.createElement = tag => { const e = make(tag); if (tag === 'tbody') Object.defineProperty(e, 'rows', { get: () => parsed(e.html).rows }); return e; }; }
// The board: its markup parsed once per draw, so what the page sets on a part (its share of the bar) is read back from it.
const FLOW = document.getElementById('queue-flow'), TABLE = document.getElementById('queue-table'), BOARD = { html: null, tree: parsed('') }, FLOW_CLASS = {};
const board = () => { if (BOARD.html !== FLOW.html) { BOARD.html = FLOW.html; BOARD.tree = parsed(FLOW.html); } return BOARD.tree; };
FLOW.querySelectorAll = sel => board().querySelectorAll(sel);
FLOW.classList.toggle = (name, on) => { FLOW_CLASS[name] = !!on; };
const said = n => n.textContent.replace(/\s+/g, ' ').trim();
const flowOpen = key => FLOW.listeners.click[0]({ target: { closest: s => s === '[data-flow-open]' ? { dataset: { flowOpen: key } } : null } });
const shownView = () => (ELS['queue-filters'].html.match(/<select id="f-qview"[^>]*>(.*?)<\/select>/) || ['', ''])[1].match(/value="(\w+)" selected/)?.[1];
// Each column: its name, its count and each card as [repo, what, detail, age, state, the repo key it opens].
const columns = () => board().querySelectorAll('section').filter(s => s.matches('.flow-col')).map(s => ({ name: s.attrs['aria-label'], none: s.matches('.none'),
  head: said(s.querySelectorAll('h3')[0]), empty: s.querySelectorAll('.flow-none').map(said),
  cards: s.querySelectorAll('.flow-card').map(b => [...['.repo', '.what', '.detail', '.age'].map(c => b.querySelectorAll(c).map(said).join('')), b.dataset.state, b.dataset.flowOpen]) }));
// Each repo's line in Stages: its name, the key it opens, and each part of its bar as [stage, text, the share the page set].
const stageRows = () => board().querySelectorAll('.stage-row').map(b => ({ repo: said(b.querySelectorAll('.repo')[0]), opens: b.dataset.flowOpen, tag: b.tag,
  bar: b.querySelectorAll('.stage-bar')[0].kids.filter(k => typeof k !== 'string').map(x => [x.dataset.stage, said(x), x.style.flexGrow]) }));
"""
#: The page's kept choices: today.js reads the Queue's view from localStorage as it is read, so this stands before it.
KEPT = "var STORE = %s; var localStorage = { getItem: k => k in STORE ? STORE[k] : null, setItem: (k, v) => { STORE[k] = String(v); } };\n"


class TheFlow(QueueView):
    """Operator 2026-12-24: the Queue has a view choice, a dropdown since 2026-12-26. Table is the list per repo; Flow is one board of every repo's rows,
    a column per state; Stages is what needs the operator beside one bar per repo. A card or a repo's line opens that repo
    in the table, where the row's controls are. The choice is kept in localStorage under sd.queue.view."""

    def run_flow(self, body, kept=None, **more):
        return self.run_view(body, before=FLOW_DOM, first=KEPT % json.dumps(kept or {}), **more)

    def test_the_view_select_reads_table_flow_stages_and_the_table_shows_first(self):
        out = self.run_flow("R.bar = ELS['queue-filters'].html; R.view = shownView(); R.hidden = [!!TABLE.hidden, !!FLOW.hidden];")
        # A view choice has no All: every option is a view.
        self.assertIn('<label class="label" for="f-qview">View</label><select id="f-qview" class="fsel" data-pick="qview">'
                      '<option value="table" selected>Table</option><option value="flow">Flow</option>'
                      '<option value="stages">Stages</option></select>', out["R"]["bar"])
        self.assertEqual(out["R"]["view"], "table")
        self.assertEqual(out["R"]["hidden"], [False, True], "the table shows and the board is hidden")

    def test_the_parked_column_leads_the_flow_as_its_box_leads_the_row(self):
        """Operator 2026-12-26 (sd:15983): "move parked to the left in the columns and filter"."""
        from sd_dashboard import tasks_screen
        made = self.item("Set aside", kind="task", priority=4, repo=str(self.checkout))
        self.connection.execute("UPDATE item SET status = 'parked', fields = json_set(COALESCE(fields, '{}'), '$.park',"
                                " json_object('from', status, 'at', ?)) WHERE id = ?", (NOW, made))
        answers = {"/api/tasks": [200, tasks_screen.document(self.connection, now=NOW)]}
        out = self.run_flow("pickView('flow'); R.cols = columns();", answers=answers, search="?show=parked")
        names = [c["name"] for c in out["R"]["cols"]]
        self.assertIn("parked", names)
        self.assertEqual(names[0], "parked", names)

    def test_flow_hides_the_table_and_draws_one_column_per_state(self):
        out = self.run_flow("pickView('flow'); R.view = shownView(); R.hidden = [!!TABLE.hidden, !!FLOW.hidden];"
                            " R.cols = columns(); R.stages = FLOW_CLASS.stages; R.rows = stageRows();")
        self.assertEqual(out["R"]["view"], "flow")
        self.assertEqual(out["R"]["hidden"], [True, False], "the board shows in place of the table")
        self.assertIs(out["R"]["stages"], False)
        self.assertEqual(out["R"]["rows"], [], "Flow draws no bar per repo")
        # Every repo's rows at once, in the order work moves, blocked last, each with its count.
        self.assertEqual([c["head"] for c in out["R"]["cols"]], ["working 5", "next 2", "merging 1", "blocked 2"])
        self.assertEqual([c["name"] for c in out["R"]["cols"]], ["working", "next", "merging", "blocked"])
        working = {card[1]: card for card in out["R"]["cols"][0]["cards"]}
        self.assertEqual(list(working), ["#40 Live work", "queue-notes-1", "sd1775-2", "#7 Seven", "#41 Port the page"])
        self.assertEqual([card[0] for card in working.values()], ["system", "system", "system", "alpha", "sd"])

    def test_a_card_holds_its_rows_text_state_and_repo_and_none_of_its_controls(self):
        out = self.run_flow("pickView('flow'); R.cols = columns(); open('system'); R.table = ELS.queue.html;")
        cards = {card[1]: card for col in out["R"]["cols"] for card in col["cards"]}
        key = str(self.checkout)
        # What, Detail and Age as the table's row says them; the state is the row's lamp; the card opens the row's repo.
        self.assertEqual(cards["#9 Old failure, since retried"], [
            "system", "#9 Old failure, since retried",
            "position 1 · gate success (sd-check pass) · early review blocking · head bbbbbbbbbbbb", "#1", "queued", key])
        self.assertEqual(cards["#40 Live work"], ["system", "#40 Live work", "worktree pack-40 branch name", "30m", "ok", key])
        self.assertEqual(cards["#7 Seven"][3:], ["20m 0s", "caution", "/repos/alpha"])
        self.assertEqual(cards["#4 Moved head"][4], "warning")
        # The row's controls and its marker's words stay in the table: one place acts.
        self.assertIn('data-act="hold" data-item="9"', out["R"]["table"])
        self.assertIn('<span class="sr">waiting · </span>next', out["R"]["table"])
        said = " ".join(" ".join(card[:4]) for card in cards.values())
        for control in ("Hold", "Cancel…", "Release…", "Top", "waiting ·", "needs you ·"):
            self.assertNotIn(control, said)

    def test_a_state_with_no_row_keeps_its_column_and_says_so(self):
        doc = queue_screen.document(self.connection, now=NOW)
        doc["lanes"][0]["rows"] = [row for row in doc["lanes"][0]["rows"] if row["state"] != "merging"]
        out = self.run_flow("pickView('flow'); R.cols = columns();", answers={"/api/queue": [200, doc]})
        merging = out["R"]["cols"][2]
        self.assertEqual([merging["name"], merging["head"], merging["none"], merging["cards"], merging["empty"]],
                         ["merging", "merging 0", True, [], ["Nothing merging."]])
        self.assertEqual([c["none"] for c in out["R"]["cols"]], [False, False, True, False])

    def test_a_filters_rows_get_their_own_column_only_while_it_is_on(self):
        out = self.run_flow("pickView('flow'); R.off = columns().map(c => c.name); press('ended'); R.on = columns();")
        self.assertNotIn("ended", out["R"]["off"])
        self.assertEqual([c["name"] for c in out["R"]["on"]], ["working", "next", "merging", "ended", "blocked"])
        self.assertIn("gamma", [card[0] for card in out["R"]["on"][3]["cards"]])

    def test_stages_lists_what_needs_you_beside_one_bar_per_repo(self):
        out = self.run_flow("pickView('stages'); R.view = shownView(); R.hidden = [!!TABLE.hidden, !!FLOW.hidden];"
                            " R.stages = FLOW_CLASS.stages; R.cols = columns(); R.rows = stageRows(); R.html = FLOW.html;")
        self.assertEqual(out["R"]["view"], "stages")
        self.assertEqual(out["R"]["hidden"], [True, False])
        self.assertIs(out["R"]["stages"], True, "the board carries .stages, which today.css lays out")
        # Needs you: the blocked rows, as cards.
        self.assertEqual([[c["name"], c["head"]] for c in out["R"]["cols"]], [["Needs you", "Needs you 2"]])
        self.assertEqual([card[1] for card in out["R"]["cols"][0]["cards"]], ["#5 Prepared only", "#4 Moved head"])
        # By repo: a button per repo that opens it, its rows counted per state in the order work moves.
        key = str(self.checkout)
        self.assertIn('<section class="stage-rows" aria-label="Stages by repo"><h3>By repo <span class="n">3</span></h3>', out["R"]["html"])
        self.assertEqual([[r["repo"], r["opens"], r["tag"]] for r in out["R"]["rows"]],
                         [["system", key, "button"], ["alpha", "/repos/alpha", "button"], ["sd", "~/repos/sd", "button"]])
        self.assertEqual([[part[0], part[1]] for part in out["R"]["rows"][0]["bar"]],
                         [["working", "3 working"], ["next", "2 next"], ["merging", "1 merging"], ["blocked", "2 blocked"]])
        self.assertEqual([part[:2] for part in out["R"]["rows"][1]["bar"]], [["working", "1 working"]])

    def test_a_stage_bars_parts_get_their_share_from_script_and_no_style_attribute(self):
        """The page's policy refuses a style attribute, so each part's flex-grow is set on the element once drawn."""
        out = self.run_flow("pickView('stages'); R.rows = stageRows(); R.html = FLOW.html;")
        self.assertNotIn("style=", out["R"]["html"])
        self.assertIn('<span data-stage="working" data-grow="3">3 working</span>', out["R"]["html"])
        self.assertEqual([part[2] for part in out["R"]["rows"][0]["bar"]], ["3", "2", "1", "2"])
        self.assertEqual([part[2] for part in out["R"]["rows"][2]["bar"]], ["1"])

    def test_stages_with_nothing_blocked_or_failing_says_so(self):
        doc = queue_screen.document(self.connection, now=NOW)
        doc["lanes"][0]["rows"] = [row for row in doc["lanes"][0]["rows"] if row["state"] != "blocked"]
        out = self.run_flow("pickView('stages'); R.cols = columns(); R.rows = stageRows();", answers={"/api/queue": [200, doc]})
        self.assertEqual([out["R"]["cols"][0]["head"], out["R"]["cols"][0]["empty"]], ["Needs you 0", ["Nothing is blocked or failing."]])
        self.assertNotIn("blocked", [part[0] for part in out["R"]["rows"][0]["bar"]])

    def test_a_row_that_fails_needs_you_whatever_its_state(self):
        """A warning row that is not blocked (an ended build that was interrupted) is listed under Needs you."""
        out = self.run_flow("press('ended'); pickView('stages'); R.cols = columns(); R.rows = stageRows();")
        need = out["R"]["cols"][0]["cards"]
        self.assertEqual([card[4] for card in need], ["warning"] * len(need))
        self.assertIn("gamma", [card[0] for card in need])
        self.assertEqual([r["bar"] for r in out["R"]["rows"] if r["repo"] == "gamma"][0][0][:2], ["ended", "1 ended"])

    def test_a_card_opens_its_repo_in_the_table(self):
        for view in ("flow", "stages"):
            with self.subTest(view=view):
                out = self.run_flow(f"pickView('{view}'); flowOpen('/repos/alpha'); R.view = shownView(); R.repos = repos();"
                                    " R.hidden = [!!TABLE.hidden, !!FLOW.hidden]; R.kept = STORE['sd.queue.view'];")
                self.assertEqual(out["R"]["view"], "table")
                self.assertEqual(out["R"]["hidden"], [False, True])
                self.assertEqual(out["R"]["repos"], ["system:false", "alpha:true", "sd:false"])
                self.assertEqual(out["R"]["kept"], "table")

    def test_a_press_on_the_board_but_no_card_changes_nothing(self):
        out = self.run_flow("pickView('flow'); FLOW.listeners.click[0]({ target: { closest: () => null } });"
                            " R.view = shownView(); R.kept = STORE['sd.queue.view'];")
        self.assertEqual(out["R"]["view"], "flow")
        self.assertEqual(out["R"]["kept"], "flow")

    def test_a_change_keeps_the_keyboard_on_the_select(self):
        out = self.run_flow("pickView('flow');")
        self.assertEqual(out["focus"], "qview", "the redraw replaced the select, so the pick lost the keyboard")

    def test_a_refresh_that_changes_no_filter_leaves_the_bar_as_it_stands(self):
        """The Queue reads again every 30 s, and a redraw would close the list the operator has open."""
        out = self.run_flow("const bar = ELS['queue-filters'], put = bar.replaceChildren; let drawn = 0;"
                            " bar.replaceChildren = function (...a) { drawn += 1; return put.apply(this, a); };"
                            " open('system'); R.same = drawn; press('ended'); R.changed = drawn;")
        self.assertEqual([out["R"]["same"], out["R"]["changed"]], [0, 1])

    def test_the_choice_is_kept_and_the_page_starts_in_it(self):
        out = self.run_flow("pickView('flow'); R.flow = STORE['sd.queue.view']; pickView('stages'); R.stages = STORE['sd.queue.view'];"
                            " pickView('table'); R.table = STORE['sd.queue.view'];")
        self.assertEqual([out["R"]["flow"], out["R"]["stages"], out["R"]["table"]], ["flow", "stages", "table"])
        for kept, hidden, rows in (("flow", [True, False], 0), ("stages", [True, False], 3), ("table", [False, True], 0)):
            with self.subTest(kept=kept):
                out = self.run_flow("R.view = shownView(); R.hidden = [!!TABLE.hidden, !!FLOW.hidden]; R.rows = stageRows().length;"
                                    " R.cols = columns().length;", kept={"sd.queue.view": kept})
                self.assertEqual(out["R"]["view"], kept)
                self.assertEqual([out["R"]["hidden"], out["R"]["rows"]], [hidden, rows])
                self.assertEqual(out["R"]["cols"], {"flow": 4, "stages": 1, "table": 0}[kept])

    def test_a_kept_value_that_names_no_view_is_the_table(self):
        out = self.run_flow("R.view = shownView(); R.hidden = [!!TABLE.hidden, !!FLOW.hidden];", kept={"sd.queue.view": "board"})
        self.assertEqual(out["R"]["view"], "table")
        self.assertEqual(out["R"]["hidden"], [False, True])

    def test_a_browser_that_refuses_storage_still_switches_for_this_page(self):
        refuses = "var localStorage = { getItem() { throw new Error('denied'); }, setItem() { throw new Error('denied'); } };\n"
        out = self.run_view("R.first = shownView(); pickView('stages'); R.then = shownView(); R.rows = stageRows().length;"
                            " flowOpen('/repos/alpha'); R.back = shownView();", before=FLOW_DOM, first=refuses)
        self.assertEqual(out["R"]["first"], "table")
        self.assertEqual(out["R"]["then"], "stages")
        self.assertEqual(out["R"]["rows"], 3)
        self.assertEqual(out["R"]["back"], "table")

    def test_the_board_and_the_table_share_the_queues_section_and_heading(self):
        html = (V2 / "today.html").read_text(encoding="utf-8")
        sections = re.findall(r'<section[^>]*id="view-queue".*?\n    </section>', html, re.S)
        self.assertEqual(len(sections), 1)
        self.assertRegex(sections[0], r'(?s)<tbody id="queue">.*</table>\s*<div class="flow" id="queue-flow" aria-labelledby="queue-h" hidden></div>')
        self.assertIn('id="queue-h"', sections[0])

    def test_the_style_sheet_lays_out_what_the_board_draws(self):
        """Each class and attribute queueView writes has its rule in today.css; a part's share is flex-grow, set by script."""
        css = re.sub(r"/\*.*?\*/", "", (V2 / "static" / "today.css").read_text(encoding="utf-8"), flags=re.S)
        for selector in (".flow {", ".flow-col {", ".flow-col.none {", ".flow-card {", '.flow-card[data-state="warning"] {',
                         ".flow-none {", ".flow.stages > .flow-col {", ".stage-rows {", ".stage-row {",
                         ".stage-bar {", ".stage-bar > span {", '.stage-bar > [data-stage="blocked"] {'):
            self.assertIn(selector, css)
        self.assertRegex(css, r"\.stage-bar \{[^}]*display: flex")
        self.assertRegex(css, r"\.stage-bar > span \{[^}]*flex: 1 0 auto")
        self.assertRegex(css, r"\.flow \{[^}]*display: flex")
        self.assertRegex(css, r"\.flow > section \{ margin-top: 0; \}", "the shell's section rhythm lowers each column after the first")

    def test_the_hidden_board_is_not_drawn(self):
        """`.flow` sets display, and an author rule outranks the browser's own rule for the hidden attribute: back in Table,
        the board's last cards stayed under the table. The sheet hides the hidden board itself."""
        rules = page_rules()
        shows = [(at, sel) for at, sel, body in rules if sel in (".flow", ".flow.stages") and DISPLAY.search(body)]
        hides = [(at, sel) for at, sel, body in rules if sel == ".flow[hidden]" and DISPLAY.findall(body) == ["none"]]
        self.assertTrue(shows, "the board's own display rule moved: read today.css again")
        self.assertTrue(hides, "no rule hides the hidden board: .flow { display: flex } outranks [hidden]")
        for at, sel in shows:
            self.assertGreater((specificity(".flow[hidden]"), hides[-1][0]), (specificity(sel), at), f"{sel} outranks .flow[hidden]")


class TheMovedAddresses(unittest.TestCase):
    """pack sd:7234: Today's old #view=queues and #view=motion open the Queue view; /queue redirects (TheMove)."""

    def test_an_old_queues_hash_lands_on_the_queue_view(self):
        block = re.search(r"^// moved:start\n(.*?)^// moved:end$", TODAY_JS, re.S | re.M).group(1)
        for was in ("queues", "motion"):
            script = ("var window = globalThis, OUT = {}; var location = { hash: '#view=%s', search: '?row=x', replace: u => { OUT.replaced = u; } };\n"
                      "var history = { replaceState: (a, b, u) => { OUT.url = u; } };\n" % was
                      + block + "\nfunction run() { return JSON.stringify(OUT); }\n")
            result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True,
                                    timeout=60, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), {"url": "/today?row=x#view=queue"})


class TheRegistration(unittest.TestCase):
    """pack sd:7234: Today serves the lane's routes; no Queue page, rail entry or script is left."""

    def test_today_serves_the_queue_routes_and_no_queue_page_is_left(self):
        from test_v2_registry import api_paths, registry

        pages = {page.name: page for page in registry().PAGES}
        self.assertNotIn("queue", pages)
        self.assertEqual(tuple(api_paths(pages["today"])), ("/api/queue", "/api/queue/move", "/api/queue/builds",
                                                            "/api/queue/builds/retry", "/api/queue/builds/pickup", "/api/queue/runner",
                                                            "/api/queue/prs/check", "/api/triage/decline"))
        self.assertNotIn("Queue", v2.SECTIONS)
        self.assertNotIn("'Queue'", GROUP_BLOCK)
        for gone in ("queue.html", "static/queue.js", "static/queue.css", "pages/queue.py"):
            self.assertFalse((V2 / gone).exists(), gone)


if __name__ == "__main__":
    unittest.main()
