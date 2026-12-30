"""Metrics' lane queue report (sd:14215): `lane_runs.read`, its route and `lane-runs.js`.

The figures are the operator's cross-check rule (note 134772): merged lane entries whose run started in the window,
lane time from `started_at` to `finished_at`, counted once they had ended by the read.
"""

from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sd_dashboard import lane_runs, pack_library, v2
from support import NOW, ScreenCase, with_built_ins  # type: ignore[import-not-found]
from test_v2_tasks import SHELL, STAND_IN  # type: ignore[import-not-found]
from test_v2_today import OSASCRIPT  # type: ignore[import-not-found]
from test_workflow_actions import BrowserSession  # type: ignore[import-not-found]

V2 = Path(v2.__file__).resolve().parent
LANE_JS = (pack_library().parent / "plugins" / "metrics" / "pages" / "static" / "lane-runs.js").read_text(encoding="utf-8")
MARKUP_JS = (V2 / "static" / "markup.js").read_text(encoding="utf-8")
LOCAL = timezone(timedelta(hours=-7))


def at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


class Rows(ScreenCase):
    def entry(self, entry, status, started, finished, *, repository="example/alpha", item=1, enqueued=None,
              body=None, written=None):
        """One lane entry's newest checkpoint row, stamped when it was written (its finish, else its start)."""
        row = body if body is not None else json.dumps(
            {"id": entry, "item": item, "title": f"Item {item}", "status": status, "enqueued_at": enqueued,
             "started_at": started, "finished_at": finished})
        self.connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                                (f"lane:v1:{repository}:{entry}", written or finished or started, row))
        self.connection.commit()


class TheReader(Rows):
    def test_merged_runs_started_in_the_window_and_ended_by_the_read_give_the_median_and_longest(self):
        self.entry("a", "merged", "2026-09-05T10:00:00Z", "2026-09-05T10:30:00Z", enqueued="2026-09-05T09:00:00Z")
        self.entry("b", "merged", "2026-09-05T11:00:00Z", "2026-09-05T11:50:00Z", enqueued="2026-09-05T10:50:00Z")
        self.entry("c", "merged", "2026-09-05T12:00:00Z", "2026-09-05T12:40:00Z")
        self.entry("d", "merged", "2026-09-05T13:00:00Z", "2026-09-05T14:30:00Z")
        self.entry("early", "merged", "2026-09-05T05:59:00Z", "2026-09-05T07:00:00Z")   # started before the window
        self.entry("late", "merged", "2026-09-05T15:00:00Z", "2026-09-05T16:00:00Z")    # ended after the read
        self.entry("failed", "failed", "2026-09-05T09:00:00Z", "2026-09-05T09:05:00Z")
        self.entry("never", "cancelled", None, "2026-09-05T08:00:00Z")                  # never started: by its end
        self.entry("waiting", "pending", None, None, written="2026-09-05T08:00:00Z")
        found = lane_runs.read(self.connection, now="2026-09-05T15:30:00Z", since=at("2026-09-05T06:00:00"),
                               until=at("2026-09-05T15:30:00"))
        summary = found["summary"]
        self.assertEqual((summary["ended"], summary["merged"], summary["failed"], summary["other"], summary["timed"]),
                         (6, 4, 1, 1, 4))
        # 30, 50, 40, 90 min: the median of an even count is the mean of the middle two, 45 min.
        self.assertEqual((summary["median"], summary["max"], summary["wait"], summary["share"]), (2700, 5400, 2100, 4 / 6))
        self.assertEqual([run["seconds"] for run in found["runs"]], [1800, 3000, 2400, 5400])

    def test_a_later_status_row_is_the_entrys_one_and_a_retry_counts_once(self):
        self.entry("a", "failed", "2026-09-06T08:00:00Z", "2026-09-06T08:05:00Z")
        self.entry("a", "merged", "2026-09-06T09:00:00Z", "2026-09-06T09:30:00Z")
        found = lane_runs.read(self.connection, now=NOW, days=1)
        self.assertEqual((found["summary"]["ended"], found["summary"]["merged"], found["summary"]["median"]), (1, 1, 1800))

    def test_the_window_is_the_last_1_7_or_30_days_before_now(self):
        for days_ago in (0.5, 3, 20, 40):
            start = at(NOW[:19]) - timedelta(days=days_ago)
            self.entry(f"e{days_ago}", "merged", start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                       (start + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        merged = {days: lane_runs.read(self.connection, now=NOW, days=days)["summary"]["merged"] for days in (1, 7, 30)}
        self.assertEqual(merged, {1: 1, 7: 2, 30: 3})
        with self.assertRaisesRegex(ValueError, "not a lane report window"):
            lane_runs.read(self.connection, now=NOW, days=2)

    def test_repositories_match_exactly_and_the_list_does_not_follow_the_choice(self):
        for name in ("example/alpha", "example/alphabet", "other/alpha"):
            self.entry("a", "merged", "2026-09-06T09:00:00Z", "2026-09-06T09:10:00Z", repository=name)
        found = lane_runs.read(self.connection, now=NOW, days=1, repositories=["example/alpha"])
        self.assertEqual([repo["repo"] for repo in found["repos"]], ["example/alpha"])
        self.assertEqual(found["repositories"], ["example/alpha", "example/alphabet", "other/alpha"])
        self.assertEqual(found["chosen"], ["example/alpha"])
        for bad in ("Example/Alpha", "../alpha", "example/alpha\n", "", "a" * 50 + "/x", "example/al pha"):
            with self.assertRaisesRegex(ValueError, "not a repository"):
                lane_runs.read(self.connection, now=NOW, repositories=[bad])

    def test_a_row_that_does_not_read_is_counted_unreadable_and_nowhere_else(self):
        self.entry("junk", "merged", None, None, body="{not json", written="2026-09-06T09:00:00Z")
        self.entry("list", "merged", None, None, body="[]", written="2026-09-06T09:00:00Z")
        self.entry("stamp", "merged", "yesterday", "2026-09-06T09:00:00Z")
        self.entry("naive", "merged", "2026-09-06T08:00:00", "2026-09-06T09:00:00")
        self.entry("backwards", "merged", "2026-09-06T09:00:00Z", "2026-09-06T08:00:00Z")
        found = lane_runs.read(self.connection, now=NOW, days=1)
        self.assertEqual(found["unreadable"], 4)
        # A run that ends before it starts ended, with no lane time, never a negative one.
        self.assertEqual((found["summary"]["ended"], found["summary"]["timed"], found["runs"]), (1, 0, []))

    def test_an_entry_the_breaker_tripped_counts_as_other_by_its_trip(self):
        """Lead review: a tripped entry carries `tripped_at` and no `finished_at`; unread, it overstated the share."""
        self.entry("a", "merged", "2026-09-06T09:00:00Z", "2026-09-06T09:30:00Z")
        self.entry("b", "tripped", None, None, written="2026-09-06T10:00:00Z", body=json.dumps(
            {"id": "b", "item": 2, "status": "tripped", "enqueued_at": "2026-09-06T10:00:00Z",
             "tripped_at": "2026-09-06T10:00:00Z"}))
        found = lane_runs.read(self.connection, now=NOW, days=1)
        summary = found["summary"]
        self.assertEqual((summary["ended"], summary["merged"], summary["other"], summary["share"], found["unreadable"]),
                         (2, 1, 1, 0.5, 0))

    def test_a_status_that_is_no_text_is_unreadable_and_fails_no_report(self):
        self.entry("a", "merged", "2026-09-06T09:00:00Z", "2026-09-06T09:30:00Z")
        for name, status in (("b", ["merged"]), ("c", {"is": "merged"}), ("d", None)):
            self.entry(name, status, "2026-09-06T09:00:00Z", "2026-09-06T09:30:00Z")
        found = lane_runs.read(self.connection, now=NOW, days=1)
        self.assertEqual((found["summary"]["ended"], found["unreadable"]), (1, 3))

    def test_days_are_counted_in_the_zone_asked(self):
        self.entry("a", "merged", "2026-09-06T04:00:00Z", "2026-09-06T05:00:00Z")   # 22:00 local, the 5th
        self.entry("b", "merged", "2026-09-06T08:00:00Z", "2026-09-06T08:20:00Z")   # 01:20 local, the 6th
        self.entry("c", "merged", "2026-09-06T09:00:00Z", "2026-09-06T09:40:00Z")
        found = lane_runs.read(self.connection, now=NOW, days=1, zone=LOCAL)
        self.assertEqual(found["by_day"], [{"day": "2026-09-05", "merged": 1, "median": 3600},
                                           {"day": "2026-09-06", "merged": 2, "median": 1800}])


class TheRoute(BrowserSession):
    def setUp(self):
        super().setUp()
        with_built_ins(self)

    def test_the_route_takes_a_window_and_repositories_alone(self):
        self.assertEqual(self.request("/api/metrics/lane-runs")[0], 403)
        cookie = {"Cookie": self.cookie}
        for query in ("days=2", "days=7&days=1", "x=1", "repo=../x", "repo=Example/Alpha", "days="):
            self.assertEqual(self.request(f"/api/metrics/lane-runs?{query}", headers=cookie)[0], 400, query)
        status, _, body = self.request("/api/metrics/lane-runs?days=30&repo=example/alpha&repo=other/beta",
                                       headers=cookie)
        found = json.loads(body)
        self.assertEqual((status, found["error"], found["days"], found["chosen"]),
                         (200, "", 30, ["example/alpha", "other/beta"]))

    def test_the_page_loads_the_script_after_metrics_js(self):
        status, _, body = self.request("/metrics")
        scripts = re.findall(r'<script src="/ui/([^"?]+)', body)
        self.assertEqual((status, scripts[scripts.index("metrics/metrics.js") + 1]), (200, "metrics/lane-runs.js"))
        self.assertEqual(self.request("/ui/metrics/lane-runs.js")[0], 200)


DOC = {"error": "", "days": 7, "since": "2026-08-30T12:00:00+00:00", "until": "2026-09-06T12:00:00+00:00",
       "unreadable": 1, "repositories": ["example/alpha", "other/beta"], "chosen": [],
       "summary": {"ended": 4, "merged": 3, "failed": 1, "other": 0, "share": 0.75, "timed": 3, "median": 2856,
                   "max": 5448, "wait": 600},
       "repos": [{"repo": "example/alpha", "ended": 4, "merged": 3, "failed": 1, "other": 0, "share": 0.75,
                  "timed": 3, "median": 2856, "max": 5448, "wait": 600}],
       "runs": [{"repo": "example/alpha", "item": 7, "title": "<b>x</b>", "finished": "2026-09-01T12:00:00+00:00",
                 "seconds": 2856, "wait": 600},
                {"repo": "example/alpha", "item": 8, "title": "y", "finished": "2026-09-03T12:00:00+00:00",
                 "seconds": 5448, "wait": 600}],
       "by_day": [{"day": "2026-09-01", "merged": 1, "median": 2856}, {"day": "2026-09-03", "merged": 1, "median": 5448}]}


class TheScript(ScreenCase):
    """lane-runs.js under JavaScriptCore, its reads answered by ANSWER(path)."""

    def run_page(self, body, answer="[200, DOC]"):
        script = (STAND_IN + MARKUP_JS + f"\nvar DOC = {json.dumps(DOC)};\n"
                  + f"ANSWER = path => {answer};\n"
                  + SHELL + "window.shell.getJSON = p => fetch(p).then(r => r.json().then(o => { if (!r.ok) throw new Error(o.error); return o; }));\n"
                  # metrics.js, which loads first, sets the page's one Read again (sd:5638).
                  + "const AGAIN = window.PAGE_AGAIN = { title: 'Read the Metrics readings again', run() {} };\n"
                  + LANE_JS + "\nvar R = {};\n(async () => { try {\n"
                  # metrics.js's own DOMContentLoaded starts the first Metrics read, which says so.
                  + "(DOC_LISTENERS.DOMContentLoaded || []).forEach(f => f());\n"
                  + "document.dispatchEvent(new CustomEvent('metrics:read'));\nawait flush();\n"
                  + body + "\n} catch (e) { OUT.error = String(e) + ' ' + e.stack; } })();\n"
                  + "function run() { OUT.R = R; return JSON.stringify(OUT); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script],
                                capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertIsNone(out["error"])
        return out

    def test_the_panel_reads_7_days_and_draws_the_line_plot_table_and_choices(self):
        out = self.run_page("R.line = ELS['lr-line'].textContent; R.plot = ELS['lr-plot'].html; "
                            "R.body = ELS['lr-body'].html; R.repos = ELS['lr-repos'].html; R.win = ELS['lr-window'].html;")
        self.assertEqual(out["gets"], ["/api/metrics/lane-runs?days=7"])
        R = out["R"]
        self.assertEqual(R["line"], "Lane queue, last 7 days, every lane: 3 merges of 4 ended entries (75%), "
                                    "median lane time 47.6 min, longest 90.8 min.")
        self.assertEqual(len(re.findall(r'<circle class="lr-run"', R["plot"])), 2)
        self.assertIn('<polyline class="lr-median"', R["plot"])
        self.assertNotIn("<b>x</b>", R["plot"])
        self.assertIn("<td class=\"num\">75%</td><td class=\"num\">47.6 min</td>", R["body"])
        self.assertEqual(re.findall(r'data-lrrepo="([^"]+)"', R["repos"]), ["example/alpha", "other/beta"])
        self.assertIn('>Range</label><select id="f-lrdays" class="fsel" data-pick="lrdays"><option value="1">1 day</option>'
                      '<option value="7" selected>7 days</option><option value="30">30 days</option></select>', R["win"])

    def test_the_plots_edges_name_local_days_as_its_medians_do(self):
        out = self.run_page("Date.prototype.getDate = () => 28; ELS['lr-window'].listeners.change[0]("
                            "{ target: { type: 'select-one', dataset: { pick: 'lrdays' }, value: '30' }, currentTarget: null }); await flush();"
                            "R.plot = ELS['lr-plot'].html;")
        self.assertEqual(re.findall(r'<text class="lr-tick"[^>]*>(\d{4}-[^<]+)<', out["R"]["plot"]),
                         ["2026-08-28", "2026-09-28"])

    def test_a_window_and_a_checked_repository_read_again_with_them(self):
        out = self.run_page(
            "ELS['lr-window'].listeners.change[0]({ target: { type: 'select-one', dataset: { pick: 'lrdays' }, value: '30' }, currentTarget: null }); await flush();"
            "ELS['lr-repos'].listeners.change[0]({ target: { dataset: { lrrepo: 'other/beta' }, checked: true } }); await flush();"
            "ELS['lr-repos'].listeners.change[0]({ target: { dataset: { lrrepo: 'example/alpha' }, checked: true } }); await flush();"
            "ELS['lr-repos'].listeners.change[0]({ target: { dataset: { lrrepo: 'other/beta' }, checked: false } }); await flush();")
        self.assertEqual(out["gets"], ["/api/metrics/lane-runs?days=7", "/api/metrics/lane-runs?days=30",
                                       "/api/metrics/lane-runs?days=30&repo=other%2Fbeta",
                                       "/api/metrics/lane-runs?days=30&repo=example%2Falpha&repo=other%2Fbeta",
                                       "/api/metrics/lane-runs?days=30&repo=example%2Falpha"])

    def test_each_read_of_the_metrics_document_reads_the_lane_queue_with_its_choice(self):
        """Review of build/sd-4116: the panel joins every read of the Metrics document (`metrics:read`, sent by
        metrics.js for each caller of its reader), once per read, and leaves the page's Read again as it is."""
        out = self.run_page(
            "R.first = OUT.gets.length;"
            "ELS['lr-window'].listeners.change[0]({ target: { type: 'select-one', dataset: { pick: 'lrdays' }, value: '1' }, currentTarget: null }); await flush();"
            "ELS['lr-repos'].listeners.change[0]({ target: { dataset: { lrrepo: 'other/beta' }, checked: true } }); await flush();"
            # The stand-in answers its 7-day document whatever is asked; the redraw shows its new counts.
            "DOC = { ...DOC, summary: { ...DOC.summary, merged: 4, ended: 4, share: 1 } };"
            "document.dispatchEvent(new CustomEvent('metrics:read')); await flush();"
            "R.line = ELS['lr-line'].textContent; R.again = window.PAGE_AGAIN === AGAIN;")
        self.assertEqual(out["R"]["first"], 1, "the first Metrics read is the panel's first read, not a second one")
        self.assertEqual(out["gets"], ["/api/metrics/lane-runs?days=7", "/api/metrics/lane-runs?days=1",
                                       "/api/metrics/lane-runs?days=1&repo=other%2Fbeta",
                                       "/api/metrics/lane-runs?days=1&repo=other%2Fbeta"])
        self.assertTrue(out["R"]["again"], "Read again stays the Metrics page's own")
        self.assertTrue(out["R"]["line"].startswith("Lane queue, last 7 days, 1 repository: 4 merges of 4"), out["R"]["line"])

    def test_an_answer_to_an_older_read_is_dropped(self):
        """Two reads overlap when a Metrics read follows a choice: only the newest answer draws."""
        out = self.run_page(
            "let late; const one = DOC; ANSWER = () => new Promise(r => { late = () => r([200, { ...one, summary: { ...one.summary, merged: 9 } }]); });"
            "document.dispatchEvent(new CustomEvent('metrics:read')); await flush();"
            "ANSWER = () => [200, one]; document.dispatchEvent(new CustomEvent('metrics:read')); await flush();"
            "late(); await flush(); R.line = ELS['lr-line'].textContent;")
        self.assertIn(": 3 merges of 4 ended entries", out["R"]["line"])

    def test_a_failed_read_is_unknown_with_its_reason(self):
        out = self.run_page("R.state = ELS['lr-state'].html; R.line = ELS['lr-line'].textContent;",
                            answer="[500, { error: 'database is locked' }]")
        self.assertIn("database is locked", out["R"]["state"])
        self.assertEqual(out["R"]["line"], "Lane queue: not read.")
