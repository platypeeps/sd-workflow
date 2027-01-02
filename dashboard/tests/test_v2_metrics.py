"""The Metrics page (sd:2119), a built-in plugin since sd:16362.

What this slice promises: `/metrics` answers under the shared policy and loads
its script before `shell.js`; `/api/metrics` carries the month exactly as
`sd usage` reads it, each provider's spend per day for a
week, the week's numbers, the provider scorecard, age in
status and observed activity. Each part is guarded
on its own, so one that fails is that part's error and the page shows it as
unknown with the reason. By model sums this month's run rows per model the
run reported (sd:12593). CI health reads the merge
lane's gate runs (sd:5473); the flaky heads moved to Today (pack sd:7663).

Cap and Configure (sd:3387) post `/api/metrics/cap` and
`/api/metrics/providers` with the registry revision `/api/metrics` read. A
400 or 409 wrote nothing; any other failure leaves the outcome unknown.

`metrics.js` runs under JavaScriptCore (osascript) against the stand-in page
and shell `test_v2_tasks` defines, with the document above as its fetch answer.
The browser half -- the look at 375 px -- is a manual check recorded on the
pull request.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import io
import json
import re
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from sd_dashboard import (
    metrics_screen,
    pack_library,
    server,
    v2,
    waste_screen,
)
from sd_dashboard.v2 import pages as registry
from sd_dashboard.v2 import plugins
from sd_db import (
    add_note,
    provider_controls,
    reads,
    transition,
    upsert_repo,
    usage,
    workflow,
)
from sd_db.testing.family import patch_family
from support import (
    NOW,
    ScreenCase,
    before_5648,
    built_ins_off,
    record_cost,
    with_built_ins,
)
from test_v2_nav_split import moved
from test_v2_queue import RealLane
from test_v2_read import READ_SHELL
from test_v2_shell_shared import TheRail
from test_v2_tasks import SHELL, STAND_IN
from test_v2_today import OSASCRIPT, Refused
from test_workflow_actions import BrowserSession

V2 = Path(v2.__file__).resolve().parent
#: Metrics is a built-in plugin (sd:16362): its page serves once `sd plugin list` names it.
PLUGIN = pack_library().parent / "plugins" / "metrics" / "pages"
METRICS_JS = (PLUGIN / "static" / "metrics.js").read_text(encoding="utf-8")
MARKUP_JS = (V2 / "static" / "markup.js").read_text(encoding="utf-8")


def metrics_page(case):
    """The page the Metrics plugin registers, served for `case`."""
    with_built_ins(case)
    return next(page for page in registry.PAGES if page.section == "Metrics")


class Fixture(ScreenCase):
    """A month on a capped company bill and a plan bill, a week of window readings and three open items.

    NOW is Sunday 2026-09-06; its week starts Monday 08-31.
    """

    def setUp(self):
        super().setUp()
        for name in ("kimi", "claude"):
            self.provider(name)
        self.bill("capped", 100, "company")
        self.bill("plan", None, "plan")
        self.cost("run", "2026-09-02T10:00:00Z", provider="kimi", bill="capped", role="author", usd=80)
        self.cost("run", "2026-09-03T10:00:00Z", provider="claude", bill="plan", role="reviewer", usd=0)
        for at, window, pct in (("2026-08-30T10:00:00Z", 10080, 10),   # the day before the trend's seven: not carried
                                ("2026-09-01T08:00:00Z", 10080, 20),
                                ("2026-09-01T20:00:00Z", 10080, 30),   # the day's last reading wins
                                ("2026-09-05T20:00:00Z", 300, 99),     # another window: not on the 7-day trend
                                ("2026-09-06T09:00:00Z", 10080, 80)):
            self.cost("meter", at, provider="claude", bill="plan", window_minutes=window, used_percent=pct)
        # Budget used and the week lamps read the usage heartbeat (sd:13866): the same two windows' latest shares.
        self.connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('heartbeat', 'usage:claude', ?, ?)", (
            "2026-09-06T11:45:00Z", json.dumps({"status": "ok", "read_at": "2026-09-06T11:45:00Z", "windows": [
                {"window_minutes": 300, "used_percent": 99}, {"window_minutes": 10080, "used_percent": 80}]})))
        repo = self.repo()
        self.ready = self.item("Ready to send", status="planning", repo=repo)
        transition(self.connection, self.ready, "ready_to_send", who="sd-ship")
        self.age(self.ready, 4)
        self.item("Open and new", kind="task", repo=repo)
        done = self.item("Finished", kind="task", repo=repo)
        workflow.change_status(self.connection, done, "done", who="test")
        self.connection.commit()

    def bill(self, name, cap, basis):
        self.connection.execute("INSERT OR IGNORE INTO bill VALUES (?, ?, ?)", (name, basis, cap))
        self.connection.commit()

    def cost(self, source, at, **columns):
        row = record_cost(self.connection, source=source, **columns)
        self.connection.execute("UPDATE cost SET timestamp = ? WHERE id = ?", (at, row))
        self.connection.commit()

    def doc(self):
        return metrics_screen.document(self.connection, now=NOW)

    def work_area(self, realm):
        """A plugin page that stands for the area `realm`, of type work (sd:16132)."""
        page = registry.Page(section=realm.title(), routes=(f"/{realm}",), html="x.html", item="sd:16132",
                             area=registry.Area("box", realm=realm, type="work"))
        self.enterContext(mock.patch.object(registry, "PAGES", [*v2.CORE, page]))

    def unread_plugins(self, *skipped):
        """The plugins the server's start skipped, each a `(prefix, why)`; a list that did not read has no prefix."""
        self.enterContext(mock.patch.object(plugins, "SKIPPED", [{"prefix": prefix, "root": "", "why": why} for prefix, why in skipped]))


#: `kimi` calls a URL on the capped company bill; `claude` is a `start` entry on `sub`, so `sub` takes no cap.
REGISTRY = """bills:
  capped: {cost: company}
  plan: {cost: plan}
  sub: {cost: subscription}
providers:
  claude: {start: "claude -p", vendor: anthropic, bill: sub, roles: [author, reviewer], reader: claude-json}
  kimi: {url: "https://example.invalid/v1", model: fixture, vendor: moonshot, bill: capped, roles: [author, reviewer]}
roles:
  author: [claude, kimi]
  reviewer: [kimi, claude]
"""


class Controlled(Fixture):
    """The fixture with a provider registry beside its database, as the server finds it."""

    def setUp(self):
        super().setUp()
        (self.path.parent / "providers.yaml").write_text(REGISTRY)


class TheDocument(Fixture):
    def test_the_month_is_sd_usage_s_own_document(self):
        doc = self.doc()["usage"]
        # sd:12604: the month carries its bill split, None while dashboard.metrics_bill_split is off; sd:12593: and
        # its run spend by model, read with it.
        self.assertEqual(doc, {"error": "", **usage.read(self.connection, month=None, now=NOW).document(),
                               "split": None, "models": metrics_screen.by_model(self.connection, month="2026-09"),
                               "meter": metrics_screen._meter(self.connection, NOW)})
        self.assertEqual({b["name"]: (b["spent"], b["cap"]) for b in doc["bills"]}, {"capped": (80.0, 100.0), "plan": (0.0, None)})

    def test_the_meter_panels_read_the_usage_heartbeats_not_meter_cost_rows(self):
        """sd:13866: Budget used and the week lamps read each `usage:<provider>` heartbeat's windows; a meter cost row
        is no longer theirs (system sd:13554). A reading not ok, a removed one and a bad window carry nothing."""
        self.connection.execute("DELETE FROM cost WHERE source = 'meter'")
        self.connection.execute("DELETE FROM state WHERE kind = 'heartbeat'")
        for key, body in (
                ("usage:codex", {"status": "ok", "read_at": "2026-09-06T11:50:00+00:00", "windows": [
                    {"window_minutes": 300, "used_percent": 12}, {"window_minutes": 10080, "used_percent": 91.5},
                    {"window_minutes": True, "used_percent": 5}, {"window_minutes": 60, "used_percent": "x"}]}),
                ("usage:claude", {"status": "ok", "read_at": "2026-09-06T11:40:00Z", "accounts": [
                    {"number": 1, "pct": 10, "fetchedAt": "2026-09-06T11:39:00Z"}, {"number": 3, "active": True},
                    {"number": 2, "pct": 76, "active": True, "fetchedAt": "2026-09-06T11:38:00Z"}]}),
                ("usage:kimi", {"status": "unknown", "error": "no key", "windows": [{"window_minutes": 300, "used_percent": 1}]}),
                ("usage:gone", {"status": "removed"}),
                ("usage:broken", "not json")):
            self.connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('heartbeat', ?, ?, ?)",
                                    (key, "2026-09-06T11:55:00Z", body if isinstance(body, str) else json.dumps(body)))
        self.connection.commit()
        doc = self.doc()
        self.assertEqual(doc["usage"]["meter"], [
            {"provider": "claude", "bill": None, "window_minutes": 10080, "used_percent": 76.0, "name": "", "timestamp": "2026-09-06T11:38:00Z"},
            {"provider": "codex", "bill": None, "window_minutes": 300, "used_percent": 12.0, "name": "", "timestamp": "2026-09-06T11:50:00Z"},
            {"provider": "codex", "bill": None, "window_minutes": 10080, "used_percent": 91.5, "name": "", "timestamp": "2026-09-06T11:50:00Z"}])
        self.assertEqual(doc["attention"]["state"], "caution", doc["attention"])

    def heartbeat(self, provider, **body):
        self.connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('heartbeat', ?, ?, ?)",
                                (f"usage:{provider}", NOW, json.dumps({"status": "ok", "read_at": "2026-09-06T11:50:00Z", **body})))
        self.connection.commit()

    def test_claudes_listed_week_and_its_active_accounts_are_one_reading(self):
        """sd:16424: the claude reading lists its seven days, and its active account carries them again: one row, the
        account's. Without an account that has a share, the listed week is the reading; another window stays."""
        listed = [{"name": "seven_day", "window_minutes": 10080, "used_percent": 90},
                  {"name": "five_hour", "window_minutes": 300, "used_percent": 7}]
        for name, account, week in (("active", {"active": True, "pct": 91}, 91.0), ("not active", {"pct": 91}, 90.0),
                                    ("no share", {"active": True}, 90.0)):
            with self.subTest(name):
                self.connection.execute("DELETE FROM state WHERE kind = 'heartbeat'")
                self.heartbeat("claude", windows=listed, accounts=[{"number": 1, "fetchedAt": "2026-09-06T11:49:00Z", **account}])
                doc = self.doc()
                self.assertEqual([(row["window_minutes"], row["used_percent"]) for row in doc["usage"]["meter"]],
                                 [(300, 7.0), (10080, week)])
                self.assertEqual(doc["attention"]["n"], 1, "the badge counts the week once")

    def test_a_meter_reading_past_the_usage_strips_age_is_not_current(self):
        """sd:13866 lane review: an interrupted collector left its last reading as the current budget and lit the badge.
        A reading over `USAGE_STALE_MINUTES` old, the provider's or the active account's, or one with no time of its
        own, is left out, as the Usage strip reads it unknown."""
        for name, stamp, body in (
                ("at the limit", NOW, {"read_at": "2026-09-06T11:30:00Z"}), ("provider", NOW, {"read_at": "2026-09-06T11:29:00Z"}),
                ("account", NOW, {"read_at": "2026-09-06T11:55:00Z", "fetchedAt": "2026-09-06T11:29:00Z"}),
                ("no read time, fresh row", NOW, {}), ("account, no fetch time", NOW, {"read_at": NOW, "fetchedAt": None})):
            with self.subTest(name):
                self.connection.execute("DELETE FROM state WHERE kind = 'heartbeat'")
                window = {"window_minutes": 10080, "used_percent": 85.5}
                fetched = body.pop("fetchedAt", "none")
                full = {"status": "ok", **body, **({"windows": [window]} if fetched == "none" else
                                                  {"accounts": [{"number": 1, "active": True, "pct": 85.5, "fetchedAt": fetched}]})}
                self.connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('heartbeat', 'usage:codex', ?, ?)",
                                        (stamp, json.dumps(full)))
                self.connection.commit()
                self.assertEqual(len(self.doc()["usage"]["meter"]), 1 if name == "at the limit" else 0)

    def test_a_month_asked_is_that_months_read_and_the_badge_keeps_this_month(self):
        """pack sd:7524: ?month= reads any month, as Operations Usage's picker did; the badge stays on this month."""
        self.cost("run", "2026-08-10T10:00:00Z", provider="kimi", bill="capped", role="author", usd=120)
        doc = metrics_screen.document(self.connection, now=NOW, month="2026-08")
        past = usage.read(self.connection, month="2026-08", now=NOW).document()
        self.assertEqual({k: v for k, v in doc["usage"].items() if k != "meter"},
                         {"error": "", **{k: v for k, v in past.items() if k != "meter"}, "split": None,
                          "models": metrics_screen.by_model(self.connection, month="2026-08")})
        self.assertEqual(({b["name"]: b["spent"] for b in doc["usage"]["bills"]}, doc["usage"]["today"]),
                         ({"capped": 120.0, "plan": 0.0}, None))
        self.assertEqual(doc["attention"], self.doc()["attention"])
        # August's own meter would light other lamps; the badge stays on this month's.
        self.assertNotEqual(metrics_screen._attention({**doc["usage"], "meter": past["meter"]}, doc["trend"]),
                            doc["attention"])
        self.assertEqual(metrics_screen.document(self.connection, now=NOW, month="soon")["usage"],
                         {"error": "SdDbError: a month is YYYY-MM, not 'soon'"})

    def test_a_past_month_keeps_the_live_budget_windows(self):
        """Lead review of 960414d82: the week lamps and Budget used, now read `usage.meter`; a past month had swapped
        them for that month's last readings. Only the history follows ?month=."""
        now_meter = self.doc()["usage"]["meter"]
        self.assertTrue(now_meter)
        # The fixture's 2026-08-30 reading is August's last; the live one is 2026-09-06's.
        self.assertEqual(metrics_screen.document(self.connection, now=NOW, month="2026-08")["usage"]["meter"], now_meter)
        with mock.patch.object(metrics_screen, "slow", side_effect=sqlite3.OperationalError("database is locked")):
            failed = metrics_screen.document(self.connection, now=NOW, month="2026-08")["usage"]
        self.assertEqual((failed["error"], failed["meter"]), ("", []))
        self.assertIn("database is locked", failed["meter_error"])

    def test_a_past_month_carries_the_stale_flag_of_the_kept_meter(self):
        """pack sd:7556: a past month shows the kept snapshot's meter, so a stale snapshot makes it stale too, and
        metrics.js lights no week lamp from it. A fresh snapshot leaves the past month unflagged."""
        live = metrics_screen.slow(self.connection, "usage", now=NOW)
        for answer, flags in ((dict(live, observed="2026-09-06T11:31:00Z", stale="database is locked"),
                               {"observed": "2026-09-06T11:31:00Z", "stale": "database is locked"}),
                              (dict(live, observed="2026-09-06T11:59:00Z"), {})):
            kept = lambda name, a=answer: a if name == "usage" else metrics_screen.slow(self.connection, name, now=NOW)  # noqa: E731
            past = metrics_screen.document(self.connection, now=NOW, kept=kept, month="2026-08")["usage"]
            self.assertEqual(past["meter"], live["meter"])
            self.assertEqual({key: past[key] for key in ("observed", "stale") if key in past}, flags)

    def test_the_trend_is_each_days_spend_per_provider_and_reads_no_meter_row(self):
        """sd:14281: meter rows are retired and a heartbeat keeps one row per key, so the trend is the spend ledger's
        `run` and `bound` rows per day. setUp's meter rows sit on the same days and must not show."""
        self.cost("run", "2026-08-30T10:00:00Z", provider="kimi", bill="capped", role="author", usd=5)  # before the 7 days
        self.cost("run", "2026-09-02T11:00:00Z", provider="kimi", bill="capped", role="author", usd=1.5)
        self.cost("bound", "2026-09-06T09:00:00Z", provider="claude", bill="plan", role="author", usd=2)
        self.cost("reserved", "2026-09-06T09:30:00Z", provider="claude", bill="plan", role="author", usd=9)  # held, not spent
        trend = self.doc()["trend"]
        self.assertEqual((trend["days"][0], trend["days"][-1], len(trend["days"])), ("2026-08-31", "2026-09-06", 7))
        self.assertEqual([(s["provider"], s["points"]) for s in trend["series"]],
                         [("claude", [["2026-09-03", 0.0], ["2026-09-06", 2.0]]),
                          ("kimi", [["2026-09-02", 81.5]])])

    def test_age_counts_open_items_and_splits_out_ready_to_send(self):
        buckets = self.doc()["age"]["buckets"]
        self.assertEqual(sum(b["ready_to_send"] + b["other"] for b in buckets), 2)
        self.assertEqual([(b["label"], b["ready_to_send"]) for b in buckets if b["ready_to_send"]], [("3-6d", 1)])
        self.assertEqual([b["key"] for b in buckets], [b.key for b in reads.age_histogram([])])

    def test_age_counts_no_scheduled_occurrence_until_it_opens(self):
        """sd:5670: Tasks lists a scheduled occurrence (pack sd:5648) once it opens, so age counts it only then."""
        self.schedule(self.item("Water the plants", kind="task", repo=self.repo()), "2026-09-09")
        count = lambda: sum(b["ready_to_send"] + b["other"] for b in self.doc()["age"]["buckets"])  # noqa: E731
        self.assertEqual(count(), 2)
        with before_5648():
            self.assertEqual(count(), 3)

    def test_age_counts_no_idea(self):
        """pack sd:6743: the histogram's bars open Tasks, which lists no idea kind, so age counts none."""
        for kind in ("idea",):
            self.item(f"A {kind}", kind=kind, **({} if kind != "idea" else {"repo": self.repo()}))
        self.assertEqual(sum(b["ready_to_send"] + b["other"] for b in self.doc()["age"]["buckets"]), 2)

    def test_a_part_that_fails_is_its_error_and_the_rest_still_answer(self):
        with mock.patch.object(reads, "scorecard", side_effect=sqlite3.OperationalError("database is locked")):
            doc = self.doc()
        self.assertEqual(doc["scorecard"], {"error": "OperationalError: database is locked"})
        self.assertEqual(doc["trend"]["error"], "")
        self.assertEqual(doc["usage"]["error"], "")

    def test_the_slow_parts_come_from_the_kept_reads_with_when_they_were_observed(self):
        """sd:4955: the month and the week numbers take seconds; the server keeps them, so the request reads none."""
        kept = {name: metrics_screen.slow(self.connection, name, now=NOW) for name in metrics_screen.SLOW}
        answers = {"usage": dict(kept["usage"], observed="2026-09-06T11:59:00Z"),
                   "numbers": dict(kept["numbers"], observed="2026-09-06T11:58:00Z", stale="git did not answer")}
        with mock.patch.object(usage, "read", side_effect=AssertionError("usage.read ran")), \
                mock.patch.object(metrics_screen, "weekly_numbers", side_effect=AssertionError("weekly_numbers ran")):
            doc = metrics_screen.document(self.connection, now=NOW, kept=answers.__getitem__)
        self.assertEqual(doc["usage"], answers["usage"])
        self.assertEqual(doc["numbers"], answers["numbers"])
        self.assertEqual(kept["usage"], self.doc()["usage"])
        self.assertEqual(kept["numbers"], self.doc()["numbers"])

    def test_the_activity_reads_the_week_the_kept_numbers_read(self):
        """sd:16710: the server keeps the numbers for minutes; activity read at the request had another 168 hours."""
        for at in ("2026-08-30T11:30:00+00:00", "2026-09-06T11:30:00+00:00"):  # in the kept week, and after it
            item = self.item("Shipped", kind="task")
            self.connection.execute("UPDATE item SET status = 'done', shipped_at = ? WHERE id = ?", (at, item))
        kept = {name: metrics_screen.slow(self.connection, name, now="2026-09-06T11:00:00Z") for name in metrics_screen.SLOW}
        doc = metrics_screen.document(self.connection, now=NOW, kept=kept.__getitem__)
        rows = {row["key"]: dict(row["inputs"]) for row in doc["numbers"]["rows"]}
        self.assertEqual(rows["cost_per_shipped"]["week"], "2026-08-30 11:00 to 2026-09-06 11:00 UTC")
        self.assertEqual((doc["observed"]["since"], doc["observed"]["until"]), ("2026-08-30T11:00:00Z", "2026-09-06T11:00:00Z"))
        self.assertEqual((rows["cost_per_shipped"]["shipped items"], doc["observed"]["shipped_items"]), ("1", 1))

        def unread(name):
            raise sqlite3.OperationalError("database is locked")

        failed = metrics_screen.document(self.connection, now=NOW, kept=unread)
        self.assertEqual(failed["observed"]["until"], NOW)

    def test_a_kept_part_with_no_reading_is_its_error_and_a_stale_month_lights_no_lamp(self):
        def kept(name):
            raise sqlite3.OperationalError("database is locked")

        doc = metrics_screen.document(self.connection, now=NOW, kept=kept)
        self.assertEqual((doc["usage"], doc["numbers"]), ({"error": "OperationalError: database is locked"},) * 2)
        stale = dict(self.doc()["usage"], observed="2026-09-06T11:31:00Z", stale="database is locked")
        self.assertEqual(metrics_screen._attention(stale, self.doc()["trend"]),
                         {"state": "unknown", "n": 0, "what": "readings not read"})

    def test_by_model_sums_this_months_run_rows_and_names_the_unrecorded(self):
        """sd:12593: spend per model the run reported; a row with none reads `not recorded`, never a guess."""
        self.cost("run", "2026-09-04T10:00:00Z", provider="claude", bill="plan", role="author", usd=2.5,
                  model="claude-fixture")
        self.cost("run", "2026-09-05T10:00:00Z", provider="claude", bill="plan", role="author", usd=None,
                  model="claude-fixture")
        self.cost("run", "2026-08-31T10:00:00Z", provider="claude", bill="plan", role="author", usd=9,
                  model="claude-fixture")  # last month: not counted
        models = self.doc()["usage"]["models"]
        self.assertEqual(models, {"error": "", "month": "2026-09", "rows": [
            {"model": None, "runs": 2, "usd": 80.0, "unpriced": 0, "mixed": False},
            {"model": "claude-fixture", "runs": 2, "usd": 2.5, "unpriced": 1, "mixed": False}]})
        self.assertNotIn("unread", self.doc())
        # Review of sd:12593: the picked month is the panel's month, as Usage reads it.
        past = metrics_screen.document(self.connection, now=NOW, month="2026-08")["usage"]["models"]
        self.assertEqual(past, {"error": "", "month": "2026-08", "rows": [
            {"model": "claude-fixture", "runs": 1, "usd": 9.0, "unpriced": 0, "mixed": False}]})

    def test_a_kept_usage_month_keeps_its_own_by_model_so_the_two_add_up(self):
        """Review of build/sd-3963: By model was read live beside a kept, older usage month, so a run that landed
        after the snapshot was in By model and not in the month's total. Both come from one read now."""
        self.cost("run", "2026-09-04T10:00:00Z", provider="claude", bill="plan", role="author", usd=2.5,
                  model="claude-fixture")
        kept = {name: metrics_screen.slow(self.connection, name, now=NOW) for name in metrics_screen.SLOW}
        self.cost("run", "2026-09-05T10:00:00Z", provider="claude", bill="plan", role="author", usd=4,
                  model="claude-fixture")  # a run the kept month has not read
        doc = metrics_screen.document(self.connection, now=NOW, kept=kept.__getitem__)
        self.assertNotIn("models", doc, "no live By model beside the kept month")
        models = doc["usage"]["models"]
        self.assertEqual(sum(row["usd"] for row in models["rows"]), doc["usage"]["spent"])
        self.assertEqual([row for row in models["rows"] if row["model"]],
                         [{"model": "claude-fixture", "runs": 1, "usd": 2.5, "unpriced": 0, "mixed": False}])

    def test_by_model_is_read_in_the_months_transaction(self):
        """Review of build/sd-3963, class two reads at two moments: this month's kept read and a picked past
        month's each read By model inside the transaction that reads the month's totals."""
        seen, real = [], usage.model_rows

        def watched(connection, month):
            seen.append((month, connection.in_transaction))
            return real(connection, month)

        with mock.patch.object(usage, "model_rows", side_effect=watched):
            self.doc()
            metrics_screen.document(self.connection, now=NOW, month="2026-08")
        self.assertEqual(seen, [("2026-09", True), ("2026-09", True), ("2026-08", True)])

    def test_a_failed_by_model_leaves_the_month_read(self):
        with mock.patch.object(usage, "model_rows", side_effect=sqlite3.OperationalError("database is locked")):
            found = self.doc()["usage"]
        self.assertEqual(found["error"], "")
        self.assertEqual(found["models"], {"error": "OperationalError: database is locked"})
        self.assertEqual(found["month"], "2026-09")

    def test_no_registry_is_the_controls_error_and_the_rest_still_answer(self):
        doc = self.doc()
        self.assertEqual(doc["controls"], {"error": f"RegistryError: no provider registry at {self.path.parent.resolve() / 'providers.yaml'}"})
        self.assertEqual(doc["usage"]["error"], "")


#: The merge commit the phases fixture's merged lane entry records.
MERGED = "0123456789ab" + "0" * 28
#: sd-ship's refusal texts, as the lane keeps them in an entry's `reason` (sd:5473).
GATE = "the repository gate failed after the review cleared; the review pass is kept: sd-check fail (suite leg-shared)"
MERGE_GATE = "repo.ci is local and sd/local-gate is failure on 0123abcd: sd-check failed"
REVIEW = "local review blocking: 1/1 completed; the gate did not run, so no test has passed at this head: high x.py:1"
CONFLICT = "merging origin/main into b1 conflicts; the branch is unchanged"


def lane_run(connection, entry, status, finished, *, repository="example/alpha", item=1, head=None, expected=None,
             reason=None, step="prepare", enqueued=None, code=None):
    """One lane entry's latest checkpoint, as sd-ship's lane writes it: a failed entry names no `head`."""
    body = {"id": entry, "item": item, "title": f"Item {item}", "repository": repository, "status": status, "step": step,
            "expected_head": expected or head or "e" * 40, "head": head, "finished_at": finished, "reason": reason,
            "enqueued_at": enqueued, **({"code": code} if code else {})}
    connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                       (f"lane:v1:{repository}:{entry}", finished or NOW, json.dumps(body)))
    connection.commit()


SHARD = ("the repository gate failed again at a9f4ee0d700b; its review pass stays kept: check (exit 2): "
         "failed shard dashboard.tests.test_source_intake: 44s exit=1")
TWO_SHARDS = ("sd-check fail (precheck pass, check fail: shard tests.sd_db.test_runner_exec: 10s exit=1; "
              "shard dashboard.tests.test_source_intake: 24s exit=1) " + "the repository gate failed after the review")
TARGET = "the repository gate failed after the review cleared: sd-check fail (check fail: make target test-workspace)"


class ThePrWaits(Fixture):
    """pack sd:7859: the PR waits part, from each item's PR lane notes."""

    def pr(self, n, *lanes, repo="example/system", author="1", requested=(), observed=True):
        from sd_db import contributions
        from sd_db.writes import add_note, record_state

        url = f"https://github.com/{repo}/pull/{n}"
        item = contributions.capture(self.connection, title=f"PR {n}", changes={"pull_url": url}, who="test")["item"]["id"]
        for at, lane, state in lanes:
            add_note(self.connection, item, "comment", f"PR lane: {lane} · {state} · {url}",
                     session="contribution-observer", timestamp=at)
        if observed:
            record_state(self.connection, "checkpoint", key="contribution:github:" + url, body={"observation": {
                "operator": {"id": "1", "login": "operator"}, "author": {"id": author, "login": "someone"},
                "requested_reviewers": list(requested), "reviews": []}})
            self.connection.commit()
        return item

    def test_totals_split_on_you_and_on_reviewers_with_the_median_first_pr_to_merge_and_the_slowest(self):
        merged = self.pr(1, ("2026-09-06T08:00:00Z", "awaiting_them", "open"), ("2026-09-06T09:00:00Z", "awaiting_you", "open"),
                         ("2026-09-06T09:30:00Z", "merged", "merged"))
        waiting = self.pr(2, ("2026-09-06T10:00:00Z", "awaiting_you", "open"))
        prs = self.doc()["prs"]
        self.assertEqual({k: prs[k] for k in ("error", "items", "open", "on_you", "on_reviewers", "merged", "to_merge")},
                         {"error": "", "items": 2, "open": 1, "on_you": 1800 + 7200, "on_reviewers": 3600, "merged": 1,
                          "to_merge": 5400})
        self.assertEqual([(w["item"], w["on_you"], w["on_reviewers"], w["to_merge"], w["open"], w["on"])
                          for w in prs["repos"][0]["prs"]],
                         [(waiting, 7200, 0, None, True, "you"), (merged, 1800, 3600, 5400, False, None)])

    def test_only_the_operators_pull_requests_count_and_an_unread_one_is_named(self):
        """sd:8084: authored or asked by name counts; a team-only request, someone else's or an unread one does not."""
        at = ("2026-09-06T10:00:00Z", "awaiting_them", "open")
        mine = self.pr(1, at)
        asked = self.pr(2, at, repo="example/other", author="2", requested=["Operator"])
        self.pr(3, at, author="2")  # a team request leaves requested_reviewers empty
        unread = self.pr(4, at, author="2", observed=False)
        prs = self.doc()["prs"]
        self.assertEqual(prs["items"], 2)
        self.assertEqual({r["repo"]: [w["item"] for w in r["prs"]] for r in prs["repos"]},
                         {"example/system": [mine], "example/other": [asked]})
        self.assertEqual(prs["unknown"], [f"sd:{unread}: no reading of its author and requested reviewers"])

    def test_repos_carry_their_own_totals_most_wait_first(self):
        """sd:8084 (note 48655): one group per repository, with its totals, ordered by total wait."""
        self.pr(1, ("2026-09-06T11:00:00Z", "awaiting_you", "open"))
        self.pr(2, ("2026-09-06T08:00:00Z", "awaiting_them", "open"), ("2026-09-06T09:00:00Z", "merged", "merged"),
                repo="example/other")
        self.pr(3, ("2026-09-06T10:00:00Z", "awaiting_them", "open"), repo="example/other")
        repos = self.doc()["prs"]["repos"]
        self.assertEqual([(r["repo"], r["items"], r["open"], r["on_you"], r["on_reviewers"], r["merged"], r["to_merge"])
                          for r in repos],
                         [("example/other", 2, 1, 0, 3600 + 7200, 1, 3600), ("example/system", 1, 1, 3600, 0, 0, None)])

    def test_a_wait_on_required_checks_counts_in_the_total_and_in_neither_column(self):
        """sd:15449: a linked and an unlinked pull, each held by a gate status alone, waited on no one's column and
        left the total short."""
        from sd_db.contributions import snapshot
        from sd_db.writes import record_state

        self.pr(1, ("2026-09-06T10:00:00Z", "awaiting_them", "open"))
        mine = self.unlinked(5, events=[{"id": "c1", "actor_id": "1", "kind": "comment", "at": "2026-09-06T11:00:00Z"}])
        for url in ("https://github.com/example/system/pull/1", mine):
            seen = snapshot(self.connection, f"github:{url}")["observation"]
            record_state(self.connection, "checkpoint", key="contribution:github:" + url, body={"observation": {
                **seen, "merge_gate": {"review_required": False, "checks": ["sd/local-gate"]}}})
        self.connection.commit()
        prs = self.doc()["prs"]
        self.assertEqual((prs["on_you"], prs["on_reviewers"], prs["on_checks"]), (0, 0, 7200 + 3600))
        self.assertEqual([(w["on"], w["on_checks"]) for w in prs["repos"][0]["prs"]], [("checks", 7200), ("checks", 3600)])

    def unlinked(self, n, *, author="1", requested=(), draft=False, events=(), why=()):
        """sd:8116: a pull request observed with no item naming it."""
        from sd_db.writes import record_state

        url = f"https://github.com/example/system/pull/{n}"
        record_state(self.connection, "checkpoint", key="contribution:github:" + url, body={"observation": {
            "operator": {"id": "1", "login": "operator"}, "author": {"id": author, "login": "someone"},
            "requested_reviewers": list(requested), "reviews": [], "state": "open", "draft": draft,
            "title": f"Unlinked {n}", "repo": "example/system", "events": list(events), "why": list(why)}})
        self.connection.commit()
        return url

    def test_an_unlinked_pull_of_yours_counts_once_and_a_strangers_does_not(self):
        """sd:8116: authored or asked by name with no item counts, approximate; a linked one is counted once."""
        linked = self.pr(1, ("2026-09-06T10:00:00Z", "awaiting_them", "open"))
        mine = self.unlinked(5, events=[{"id": "c1", "actor_id": "1", "kind": "comment", "at": "2026-09-06T11:00:00Z"}])
        self.unlinked(6, author="2")
        self.unlinked(8, author="2", why=["mentioned"])
        draft = self.unlinked(7, draft=True, events=[{"id": "c2", "actor_id": "1", "kind": "comment",
                                                      "at": "2026-09-06T11:30:00Z"}])
        prs = self.doc()["prs"]
        rows = {w["url"]: w for w in prs["repos"][0]["prs"]}
        self.assertEqual(prs["items"], 3)
        self.assertEqual(prs["unknown"], [], "a row the operator is only mentioned on is left out, not unknown")
        self.assertEqual(sorted(rows), sorted([mine, draft, "https://github.com/example/system/pull/1"]))
        self.assertEqual((rows[mine]["item"], rows[mine]["approximate"], rows[mine]["on_reviewers"]), (None, True, 3600))
        self.assertEqual((rows[draft]["draft"], rows[draft]["on_you"]), (True, 1800))
        self.assertEqual(rows["https://github.com/example/system/pull/1"]["item"], linked)

    def test_a_failed_read_is_the_parts_error(self):
        from sd_db import contributions

        with mock.patch.object(contributions, "pr_waits", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual(self.doc()["prs"], {"error": "OperationalError: database is locked"})


class TheReviewRounds(Fixture):
    """sd:10401: per item, its review rounds, clean ones too, and its runs' cost, costliest first."""

    def test_an_item_with_a_three_round_build_lists_three_rounds_and_its_cost(self):
        from sd_db.writes import create_build

        repo = self.repo()
        built = self.item("Built <b>", kind="task", repo=repo)
        lead = create_build(self.connection, item=built, role="author", status="done", lane="parallel")
        self.connection.execute("UPDATE build SET scope = 'build' WHERE id = ?", (lead,))
        self.connection.execute(
            "INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, step, "
            "review_round, created_at, updated_at) VALUES ('r1', ?, 1, ?, 'build/sd-1', 'fixture', '/w', '/w', "
            "'enqueued', 2, ?, ?)", (lead, repo, NOW, NOW))
        self.cost("run", NOW, role="author", build=lead, pass_="r1", tokens_in=900, tokens_out=40, usd=4.5)
        reviews = self.doc()["reviews"]
        self.assertEqual((reviews["error"], reviews["total"]), ("", 1))
        row = reviews["items"][0]
        self.assertEqual((row["item"], row["title"], row["rounds"], row["blocking"], row["clean"], row["usd"]),
                         (built, "Built <b>", 3, 2, 1, 4.5))
        self.assertIsNone(row["finished"])

    def test_a_done_item_names_the_local_date_of_its_done_transition(self):
        """sd:11187: Finished is the local date of the item's last status change, once it is done."""
        from sd_db.writes import create_build

        repo = self.repo()
        built = self.item("Built", kind="task", repo=repo)
        lead = create_build(self.connection, item=built, role="author", status="done", lane="parallel")
        self.connection.execute("UPDATE build SET scope = 'build' WHERE id = ?", (lead,))
        self.connection.execute(
            "INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, step, "
            "review_round, created_at, updated_at) VALUES ('r1', ?, 1, ?, 'build/sd-1', 'fixture', '/w', '/w', "
            "'enqueued', 1, ?, ?)", (lead, repo, NOW, NOW))
        workflow.change_status(self.connection, built, "done", who="test")
        self.connection.execute("UPDATE note SET timestamp = '2026-09-05T12:00:00+00:00' "
                                "WHERE item = ? AND kind = 'status_change'", (built,))
        self.connection.commit()
        [row] = [row for row in self.doc()["reviews"]["items"] if row["item"] == built]
        self.assertEqual(row["finished"], "2026-09-05")

    def test_the_totals_count_every_item_past_the_listed_ones(self):
        """Lead review of build/sd-2459: the page summed the 200 listed rows for its headline; the totals are every
        item's, here 201 at one round and $1 each."""
        costs = {item: {"item": item, "runs": 1, "blocking": 1, "clean": 0, "lane": 0, "rounds": 1, "tokens_in": 1,
                        "tokens_out": 1, "usd": 1.0, "unpriced": 0} for item in range(1, 202)}
        with mock.patch.object(reads, "review_costs", return_value=costs):
            reviews = self.doc()["reviews"]
        self.assertEqual((reviews["total"], len(reviews["items"])), (201, metrics_screen.REVIEWS_MAX))
        self.assertEqual((reviews["rounds"], reviews["usd"]), (201, 201.0))

    def test_an_unknown_cost_is_listed_last_and_counted_beside_the_total(self):
        """sd:16709: an item whose cost no record prices is None, never $0, and the total says what it leaves out."""
        row = {"runs": 1, "blocking": 1, "clean": 0, "lane": 0, "rounds": 1, "tokens_in": 1, "tokens_out": 1}
        costs = {1: {**row, "item": 1, "usd": None, "unpriced": 2}, 2: {**row, "item": 2, "usd": 3.0, "unpriced": 1}}
        with mock.patch.object(reads, "review_costs", return_value=costs):
            reviews = self.doc()["reviews"]
            self.assertEqual(metrics_screen.snapshot(self.connection, now=NOW)["review_rounds"]["unpriced"], 3)
        self.assertEqual(([one["item"] for one in reviews["items"]], reviews["usd"], reviews["unpriced"]), ([2, 1], 3.0, 3))
        with mock.patch.object(reads, "review_costs", return_value={1: costs[1]}):
            self.assertIsNone(self.doc()["reviews"]["usd"])

    def test_a_failed_read_is_the_parts_error(self):
        from sd_db import reads

        with mock.patch.object(reads, "review_costs", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual(self.doc()["reviews"], {"error": "OperationalError: database is locked"})


class TheRepoFixRounds(Fixture):
    """sd:16535: per managed repo, the fix rounds of its newest reviewed builds."""

    def build(self, repo, *runs, scope="build"):
        """One build of `repo` with a run per `(review_round, session, step)`."""
        from sd_db.writes import create_build

        lead = create_build(self.connection, item=self.item("Built", kind="task", repo=repo), role="author",
                            status="done", lane="parallel")
        self.connection.execute("UPDATE build SET scope = ? WHERE id = ?", (scope, lead))
        for number, (rounds, session, step) in enumerate(runs, 1):
            self.connection.execute(
                "INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, step, "
                "session_id, review_round, created_at, updated_at) VALUES (?, ?, ?, ?, 'build/sd-1', 'fixture', "
                "'/w', '/w', ?, ?, ?, ?, ?)", (f"r{lead}-{number}", lead, number, repo, step, session, rounds, NOW, NOW))
        self.connection.commit()

    def managed(self, name):
        repo = self.repo(name)
        self.connection.execute("UPDATE repo SET managed = 1 WHERE path = ?", (repo,))
        self.connection.commit()
        return repo

    def test_a_repo_counts_its_newest_ten_reviewed_builds(self):
        hard, easy = self.managed("hard"), self.managed("easy")
        self.build(hard, (90, "old", "enqueued"))  # the eleventh newest: out
        for number in range(9):
            self.build(hard, (3 if number < 4 else 0, f"s{number}", "enqueued"))
        # A resumed run carries its session's rounds over: 2 then 3 is 3 rounds, not 5.
        self.build(hard, (2, "same", "reviewing"), (3, "same", "enqueued"))
        self.build(hard, (0, "lost", "building"))  # never reached review
        self.build(hard, (50, "draft", "enqueued"), scope="draft")
        for _ in range(5):
            self.build(easy, (0, None, "enqueued"))
        self.assertEqual(self.doc()["rounds"], {"error": "", "last": 10, "least": 5, "few": 0, "repos": [
            {"repo": "hard", "builds": 10, "fixed": 5, "mean": 1.5},
            {"repo": "easy", "builds": 5, "fixed": 0, "mean": 0.0}]})

    def test_a_repo_with_too_few_builds_is_counted_and_an_unmanaged_one_is_left_out(self):
        few, foreign = self.managed("few"), self.repo("foreign")
        for _ in range(4):
            self.build(few, (9, None, "enqueued"))
        for _ in range(5):
            self.build(foreign, (9, None, "enqueued"))
        self.assertEqual(self.doc()["rounds"], {"error": "", "last": 10, "least": 5, "few": 1, "repos": []})

    def test_a_failed_read_is_the_parts_error(self):
        with mock.patch.object(metrics_screen, "repo_fix_rounds", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual(self.doc()["rounds"], {"error": "OperationalError: database is locked"})


class TheFixRate(Fixture):
    """sd:11191: per repo, the share of items landed in 30 days a follow-up fix cited within 7 days."""

    def entry(self, *args, **kwargs):
        return ThePhases.entry(self, *args, **kwargs)

    def landed(self, item, at, commit="0123456789ab", *, claim="deliver", noted=True, train=False, closes=None):
        """A merged lane entry of `item` at `commit`, closing `closes` too, and its Landed note, which the lane writes
        on `item` alone (`sd_lane.land_note`); a reconciled train member gets none."""
        full = commit + "0" * 28
        self.entry(f"e{item}-{commit}", item, [(at, "merged", "merge")], enqueued=at.replace("+00:00", "Z"),
                   commit=full, claim=claim, branch=f"build/fix-{item}", closes=closes)
        if train:
            row = self.connection.execute("SELECT id, body FROM state WHERE key LIKE ? ORDER BY id DESC",
                                          (f"%:e{item}-{commit}",)).fetchone()
            body = {**json.loads(row["body"]), "train": {"status": "landed", "reconciled": True, "pull": 7,
                                                          "merge_commit": full}}
            self.connection.execute("UPDATE state SET body = ? WHERE id = ?", (json.dumps(body), row["id"]))
        if noted:
            self.connection.execute("INSERT INTO note (item, timestamp, kind, body) VALUES (?, ?, 'comment', ?)",
                                    (item, at, f"Landed: merged at {commit} (head ba9876543210)."))

    def filed(self, title, at, body=None):
        item = self.item(title, kind="task", repo=self.repo("/repos/fixed"), body=body)
        self.connection.execute("UPDATE item SET created_at = ? WHERE id = ?", (at, item))
        return item

    def test_a_fix_within_7_days_counts_and_one_after_8_does_not(self):
        repo = self.repo("/repos/fixed")
        one, two = self.item("One", kind="task", repo=repo), self.item("Two", kind="task", repo=repo)
        self.landed(one, "2026-08-25T10:00:00+00:00")
        self.landed(two, "2026-08-25T10:00:00+00:00")
        self.filed(f"Fix the crash sd:{one} left", "2026-08-27T10:00:00+00:00")
        self.filed(f"Fix what sd:{two} broke", "2026-09-02T10:00:01+00:00")  # 8 days on
        self.filed(f"Follow sd:{two} up", "2026-08-26T10:00:00+00:00")  # cites it, says no fix
        self.connection.commit()
        found = self.doc()["fixes"]
        self.assertEqual(found["repos"], [{"repo": "fixed", "landed": 2, "fixed": 1, "share": 0.5}])
        self.assertEqual((found["landed"], found["fixed"], found["share"]), (2, 1, 0.5))
        self.assertEqual(found["weeks"], [{"week": "2026-08-24", "landed": 2, "fixed": 1, "share": 0.5}])

    def test_a_second_landing_at_another_commit_is_a_fix_and_a_citation_is_exact(self):
        repo = self.repo("/repos/fixed")
        one, two = self.item("One", kind="task", repo=repo), self.item("Two", kind="task", repo=repo)
        self.landed(one, "2026-09-01T10:00:00+00:00")
        self.landed(one, "2026-09-03T10:00:00+00:00", commit="fedcba987654")
        self.landed(two, "2026-09-01T10:00:00+00:00")
        self.filed(f"Fix sd:{two}0 and xsd:{two}", "2026-09-02T10:00:00+00:00")
        self.connection.commit()
        found = self.doc()["fixes"]
        self.assertEqual((found["landed"], found["fixed"]), (2, 1))

    def test_an_associate_only_merge_is_no_delivery_and_a_noteless_train_member_is_one(self):
        """Lane review of build/sd-2459: the fix rate counts the deliveries Phases counts, by the same read."""
        repo = self.repo("/repos/fixed")
        recorded, trained = self.item("Recorded", kind="task", repo=repo), self.item("Trained", kind="task", repo=repo)
        self.landed(recorded, "2026-09-01T10:00:00+00:00", claim="associate-only")
        self.landed(trained, "2026-09-01T10:00:00+00:00", noted=False, train=True)
        self.filed(f"Fix sd:{trained} again", "2026-09-02T10:00:00+00:00")
        self.connection.commit()
        found = self.doc()["fixes"]
        self.assertEqual((found["landed"], found["fixed"]), (1, 1))

    def test_an_associate_only_second_merge_is_no_fix(self):
        repo = self.repo("/repos/fixed")
        one = self.item("One", kind="task", repo=repo)
        self.landed(one, "2026-09-01T10:00:00+00:00")
        self.landed(one, "2026-09-02T10:00:00+00:00", commit="fedcba987654", claim="associate-only")
        self.connection.commit()
        found = self.doc()["fixes"]
        self.assertEqual((found["landed"], found["fixed"]), (1, 0))

    def test_every_item_a_merge_closes_lands_with_its_lead(self):
        """Lead review of build/sd-2459: a bundle's merge closes its members too, but the lane notes the lead alone;
        each member is a landing, and a fix citing one, or its own second merge, counts."""
        repo = self.repo("/repos/fixed")
        lead, member, other = (self.item(name, kind="task", repo=repo) for name in ("Lead", "Member", "Other"))
        self.landed(lead, "2026-09-01T10:00:00+00:00", closes=[member, other])
        self.filed(f"Fix the crash sd:{member} left", "2026-09-02T10:00:00+00:00")
        self.landed(other, "2026-09-03T10:00:00+00:00", commit="fedcba987654")
        self.connection.commit()
        found = self.doc()["fixes"]
        self.assertEqual((found["landed"], found["fixed"]), (3, 2))
        self.assertEqual(found["repos"], [{"repo": "fixed", "landed": 3, "fixed": 2, "share": 2 / 3}])

    def test_a_citation_on_a_body_line_of_its_own_counts(self):
        """Lead review of build/sd-2459: the store keeps a body as JSON, `{"text": ...}`, where a newline is `\\n`, so
        `sd:N` after one read `nsd:N` and never matched; the body is read as its text."""
        repo = self.repo("/repos/fixed")
        one = self.item("One", kind="task", repo=repo)
        self.landed(one, "2026-09-01T10:00:00+00:00")
        self.filed("Follow-up", "2026-09-02T10:00:00+00:00", body={"text": f"Fix what broke\nsd:{one}"})
        self.connection.commit()
        found = self.doc()["fixes"]
        self.assertEqual((found["landed"], found["fixed"]), (1, 1))

    def test_only_landing_notes_inside_the_window_are_matched(self):
        """Lead review of build/sd-2459: every Landed note ever reached `_landings`, which matched each one against the
        lane entries (about 4,700 notes on the hub). Only the window's are read; an item whose lane entry delivered it
        before the window is no new landing, though its next merge lands inside it."""
        repo = self.repo("/repos/fixed")
        one, old, again = (self.item(name, kind="task", repo=repo) for name in ("One", "Old", "Again"))
        self.landed(one, "2026-09-01T10:00:00+00:00")
        self.landed(old, "2026-07-01T10:00:00+00:00")
        self.landed(again, "2026-07-01T10:00:00+00:00")
        self.landed(again, "2026-09-01T10:00:00+00:00", commit="fedcba987654")
        self.connection.commit()
        with mock.patch.object(metrics_screen, "_landings", wraps=metrics_screen._landings) as matched:
            found = self.doc()["fixes"]
        start = "2026-08-07T12:00:00"
        read = [note["timestamp"] for call in matched.call_args_list for note in call.args[0]]
        self.assertTrue(read)
        self.assertEqual([at for at in read if at < start], [])
        self.assertEqual((found["landed"], found["fixed"]), (1, 0))

    def test_a_failed_read_is_the_parts_error(self):
        with mock.patch.object(reads, "notes_opening", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual(self.doc()["fixes"], {"error": "OperationalError: database is locked"})


class TheOperatorAttention(Fixture):
    """sd:11193: questions filed, median time to their answer, and the share of lead rulings later reversed."""

    LEAD = "0b0e5f7e-0000-4000-8000-00000000000a"

    def written(self, item, at, kind, body, session=LEAD):
        return int(self.connection.execute(
            "INSERT INTO note (item, timestamp, kind, body, session) VALUES (?, ?, ?, ?, ?)",
            (item, at, kind, body, session)).lastrowid)

    def read(self):
        return metrics_screen.operator_attention(self.connection, now=NOW, zone=datetime.timezone.utc)

    def test_two_answers_after_1_and_3_hours_read_2_and_one_reversal_of_two_reads_half(self):
        one, two = self.item("One", kind="task"), self.item("Two", kind="task")
        first = self.written(one, "2026-09-01T10:00:00+00:00", "question", "Which?\nOption: a (Recommended)")
        second = self.written(two, "2026-09-01T11:00:00+00:00", "question", "Which?\nOption: b (Recommended)")
        self.written(one, "2026-09-01T11:00:00+00:00", "decision", f"Ruling on note #{first}: a", session="dashboard")
        self.written(two, "2026-09-01T14:00:00+00:00", "decision", f"Ruling on note #{second}: b", session="operator")
        kept = self.written(one, "2026-09-02T09:00:00+00:00", "decision", "Keep the guard: it is cheap.")
        undone = self.written(two, "2026-09-02T09:00:00+00:00", "decision", "Split the bundle: two areas.",
                              session=self.LEAD + ":builder")
        self.written(two, "2026-09-03T09:00:00+00:00", "decision", f"Operator 2026-09-03: reverses ruling #{undone}.",
                     session="operator")
        # A reversal on another item, or one that names a ruling written after it, reverses nothing.
        self.written(two, "2026-09-03T09:05:00+00:00", "decision", f"Reversed ruling #{kept}", session="dashboard")
        self.connection.commit()
        found = self.read()
        self.assertEqual((found["questions"], found["answered"], found["hours"]), (2, 2, 2.0))
        self.assertEqual((found["rulings"], found["reversed"], found["share"]), (2, 1, 0.5))
        self.assertEqual(found["per_day"][0], {"day": "2026-09-01", "questions": 2, "rulings": 0, "reversed": 0,
                                               "hours": 2.0})
        self.assertEqual(self.doc()["asks"]["share"], 0.5)

    def test_the_median_splits_by_who_answered(self):
        """sd:14378: Decide, a person's session and an agent's ruling, relayed or its own (sd:15044), each get
        their median; the first answer decides who answered."""
        items = [self.item(name, kind="task") for name in ("One", "Two", "Three", "Four", "Five")]
        asked = [self.written(item, "2026-09-01T10:00:00+00:00", "question", "Which?") for item in items]
        answers = [("2026-09-01T11:00:00+00:00", "a", "dashboard"),
                   ("2026-09-01T12:00:00+00:00", "a", "operator"),
                   ("2026-09-01T14:00:00+00:00", "Operator 2026-09-01: a", self.LEAD),
                   ("2026-09-01T18:00:00+00:00", "a", self.LEAD + ":builder"),
                   ("2026-09-01T20:00:00+00:00", "a", self.LEAD)]
        for item, note, (at, ruling, session) in zip(items, asked, answers, strict=True):
            self.written(item, at, "decision", f"Ruling on note #{note}: {ruling}", session=session)
        # A later answer to the same question changes nothing.
        self.written(items[0], "2026-09-02T11:00:00+00:00", "decision", f"Ruling on note #{asked[0]}: b")
        self.connection.commit()
        found = self.read()
        self.assertEqual(found["by"], {"dashboard": {"answered": 1, "hours": 1.0},
                                       "session": {"answered": 1, "hours": 2.0},
                                       "agent": {"answered": 3, "hours": 8.0}})
        self.assertEqual((found["answered"], found["hours"]), (5, 4.0))

    def test_an_agent_ruling_a_review_batch_is_the_agents_answer(self):
        """Review of build/sd-4367: `review.rule` keeps the user name as the session and the agent's id as
        `harness_session`, so the session alone read an agent's batch ruling as the operator's."""
        one = self.item("One", kind="task")
        asked = self.written(one, "2026-09-01T10:00:00+00:00", "question", "Approve?\nOption: Approve")
        self.connection.execute(
            "INSERT INTO note (item, timestamp, kind, body, session, harness_session) VALUES (?, ?, ?, ?, ?, ?)",
            (one, "2026-09-01T12:00:00+00:00", "decision", f"Ruling on note #{asked}: Approve", "operator",
             self.LEAD))
        self.connection.commit()
        found = self.read()["by"]
        self.assertEqual((found["agent"]["answered"], found["session"]["answered"]), (1, 0))

    def test_an_agent_ruling_that_says_operator_is_the_agents_answer(self):
        """sd:15044: the writing session alone says who answered (operator 2026-12-20): an agent session's ruling
        counts as the agent's whatever its text says, and a person's ruling as theirs."""
        one, two, three = (self.item(name, kind="task") for name in ("One", "Two", "Three"))
        offers = "Which store?\r\nOption: Pack store (Recommended)\r\nOption: Operator later\r\n"
        for item, text, session in ((one, "Pack store: Operator chose Pack store", self.LEAD),
                                    (two, "1: fix \u2014 Operator\u00a0chose fix", self.LEAD + ":builder"),
                                    (three, "Pack store: cheaper", "operator")):
            asked = self.written(item, "2026-09-01T10:00:00+00:00", "question", offers)
            self.written(item, "2026-09-01T11:00:00+00:00", "comment", f"On note #{asked}: Operator chose it",
                         session=session)
            self.written(item, "2026-09-01T12:00:00+00:00", "decision", f"Ruling on note #{asked}: {text}",
                         session=session)
        # An agent decision that opens with `Operator` is a lead ruling, and reverses nothing.
        kept = self.written(one, "2026-09-02T09:00:00+00:00", "decision", "Keep the guard: it is cheap.")
        self.written(one, "2026-09-03T09:00:00+00:00", "decision", f"Operator 2026-09-03: reverses ruling #{kept}.")
        self.connection.commit()
        found = self.read()
        self.assertEqual((found["by"]["session"]["answered"], found["by"]["agent"]["answered"]), (1, 2))
        self.assertEqual((found["rulings"], found["reversed"]), (2, 0))

    def test_an_unanswered_question_has_no_wait_and_an_old_one_is_outside_the_window(self):
        one = self.item("One", kind="task")
        self.written(one, "2026-09-05T10:00:00+00:00", "question", "Which?")
        self.written(one, "2026-07-01T10:00:00+00:00", "question", "Old?")
        self.connection.commit()
        found = self.read()
        self.assertEqual((found["questions"], found["answered"], found["hours"], found["share"]), (1, 0, None, None))
        self.assertEqual(found["by"]["agent"], {"answered": 0, "hours": None})

    def test_a_failed_read_is_the_parts_error(self):
        with mock.patch.object(metrics_screen, "operator_attention",
                               side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual(self.doc()["asks"], {"error": "OperationalError: database is locked"})


class TheReviewerAccuracy(Fixture):
    """sd:11190: per reviewer, what became of the blocking findings it raised in the last 30 days."""

    def blocker(self, backend, summary="Empty input crashes"):
        return {"path": "src.py", "line": 3, "severity": "high", "summary": summary, "backend": backend,
                "disposition": "blocking"}

    def test_a_fixed_finding_and_a_rebutted_one_count_for_their_reviewers(self):
        from sd_db.writes import record_state

        day = "2026-09-05T10:00:00+00:00"
        record_state(self.connection, "checkpoint", key="ship:example", timestamp=day, body={
            "item": 7, "repository": "example/repo", "branch": "build/sd-1", "passes": [
                {"started_at": "2026-09-05T09:00:00+00:00",
                 "report": {"status": "blocking", "findings": [self.blocker("codex")]}},
                {"started_at": "2026-09-05T09:30:00+00:00",
                 "report": {"status": "clean", "reviewed_by": ["codex"], "findings": []}}]})
        lead = {"repository": "example/repo", "branch": "build/sd-2", "status": "blocking",
                "findings": [self.blocker("claude", "Bad <b>")]}
        record_state(self.connection, "checkpoint", key="review:v1:example/repo:build/sd-2", timestamp=day, body=lead)
        record_state(self.connection, "checkpoint", key="ship-adjudication:lead:example", timestamp=day, body={
            "decision": "accepted", "proposal": {"bindings": {"repository": "example/repo", "branch": "build/sd-2"},
                                                 "findings": [{"response_disposition": "rebutted", "reason": "r",
                                                               "raw_finding": self.blocker("claude", "Bad <b>")}]}})
        record_state(self.connection, "checkpoint", key="ship:old", timestamp="2026-07-01T10:00:00+00:00", body={
            "item": 8, "repository": "example/repo", "branch": "build/sd-3", "passes": [
                {"started_at": "2026-07-01T09:00:00+00:00",
                 "report": {"status": "blocking", "findings": [self.blocker("codex")]}}]})
        accuracy = self.doc()["accuracy"]
        self.assertEqual(accuracy["error"], "")
        self.assertEqual([(row["reviewer"], row["fixed"], row["rejected"], row["filed"], row["open"])
                          for row in accuracy["reviewers"]], [("lane codex", 1, 0, 0, 0), ("lead claude", 0, 1, 0, 0)])
        self.assertEqual(accuracy["total"]["total"], 2, "a finding older than 30 days counts nothing")

    def test_precision_is_accepted_over_raised_by_severity_for_a_reviewer_with_a_ruling(self):
        """sd:16028: a fixed or filed blocker was accepted, a rebutted one was not, an open one is not judged yet.
        A reviewer no ruling judged has no figure, though its every finding was fixed."""
        from sd_db.writes import record_state

        day = "2026-09-05T10:00:00+00:00"
        rows = {name: {**self.blocker(backend, name), "severity": severity} for name, backend, severity in (
            ("fixed", "codex", "high"), ("rebutted", "codex", "high"), ("parked", "codex", "medium"),
            ("odd", "codex", ["high"]), ("open", "codex", "high"), ("other", "claude", "high"))}
        record_state(self.connection, "checkpoint", key="ship:example", timestamp=day, body={
            "item": 7, "repository": "example/repo", "branch": "build/sd-1", "passes": [
                {"started_at": "2026-09-05T09:00:00+00:00",
                 "report": {"status": "blocking", "findings": list(rows.values())}},
                {"started_at": "2026-09-05T09:30:00+00:00",
                 "report": {"status": "blocking", "reviewed_by": ["codex", "claude"], "findings": [rows["open"]]}}]})
        record_state(self.connection, "checkpoint", key="ship-adjudication:example", timestamp=day, body={
            "decision": "accepted", "proposal": {"bindings": {"repository": "example/repo", "branch": "build/sd-1"},
                                                 "findings": [{"response_disposition": name, "reason": "r",
                                                               "raw_finding": rows[name]} for name in ("rebutted", "parked")]}})
        self.assertEqual(self.doc()["accuracy"]["precision"], {"codex": [
            {"severity": "high", "accepted": 1, "raised": 2}, {"severity": "medium", "accepted": 1, "raised": 1},
            {"severity": "unspecified", "accepted": 1, "raised": 1}]})

    def test_only_a_completed_later_review_shows_a_fix(self):
        """Review of build/sd-2446: a clean lead review records no `findings`, so it showed no fix; a lane pass
        that failed or was refused lists none, so it showed one. Only a completed review decides."""
        from sd_db.writes import record_state

        day = "2026-09-05T10:00:00+00:00"
        lead = {"repository": "example/repo", "branch": "build/sd-4", "status": "blocking",
                "findings": [self.blocker("claude")]}
        record_state(self.connection, "checkpoint", key="review:v1:example/repo:build/sd-4", timestamp=day, body=lead)
        record_state(self.connection, "checkpoint", key="review:v1:example/repo:build/sd-4", timestamp=day, body={
            "repository": "example/repo", "branch": "build/sd-4", "status": "clean", "reviewed_by": ["claude"]})
        for key, status in (("ship:refused", "refused"), ("ship:missing", None)):
            record_state(self.connection, "checkpoint", key=key, timestamp=day, body={
                "item": 9, "repository": "example/repo", "branch": f"build/{key}", "passes": [
                    {"started_at": "2026-09-05T09:00:00+00:00",
                     "report": {"status": "blocking", "findings": [self.blocker("codex")]}},
                    {"started_at": "2026-09-05T09:30:00+00:00",
                     "report": {"status": status, "reviewed_by": ["codex"], "findings": []}}]})
        rows = {row["reviewer"]: (row["fixed"], row["open"]) for row in self.doc()["accuracy"]["reviewers"]}
        self.assertEqual(rows, {"lead claude": (1, 0), "lane codex": (0, 2)})

    def test_another_providers_clean_pass_fixes_nothing(self):
        """Lane review of build/sd-2446: a blocking Codex pass, then a clean Claude pass, showed the Codex
        finding fixed. Only a later completed pass by the same reviewer shows a fix; silence elsewhere is open."""
        from sd_db.writes import record_state

        day = "2026-09-05T10:00:00+00:00"
        record_state(self.connection, "checkpoint", key="ship:handover", timestamp=day, body={
            "item": 7, "repository": "example/repo", "branch": "build/sd-5", "passes": [
                {"started_at": "2026-09-05T09:00:00+00:00", "report": {
                    "status": "blocking", "reviewed_by": ["codex"], "findings": [self.blocker("codex")]}},
                {"started_at": "2026-09-05T09:30:00+00:00", "report": {
                    "status": "clean", "reviewed_by": ["claude"], "findings": []}}]})
        key = "review:v1:example/repo:build/sd-6"
        record_state(self.connection, "checkpoint", key=key, timestamp=day, body={
            "repository": "example/repo", "branch": "build/sd-6", "status": "blocking",
            "reviewed_by": ["codex"], "findings": [self.blocker("codex")]})
        record_state(self.connection, "checkpoint", key=key, timestamp=day, body={
            "repository": "example/repo", "branch": "build/sd-6", "status": "clean", "reviewed_by": ["claude"]})
        rows = {row["reviewer"]: (row["fixed"], row["open"]) for row in self.doc()["accuracy"]["reviewers"]}
        self.assertEqual(rows, {"lane codex": (0, 1), "lead codex": (0, 1)})

    def test_a_finding_still_raised_as_advisory_is_not_fixed(self):
        """Class pass: a later pass that still raises the finding, held or downgraded to advisory, did not
        fix it; only a comparable pass that no longer raises it at all does."""
        from sd_db.writes import record_state

        day = "2026-09-05T10:00:00+00:00"
        record_state(self.connection, "checkpoint", key="ship:advisory", timestamp=day, body={
            "item": 7, "repository": "example/repo", "branch": "build/sd-7", "passes": [
                {"started_at": "2026-09-05T09:00:00+00:00", "report": {
                    "status": "blocking", "reviewed_by": ["codex"], "findings": [self.blocker("codex")]}},
                {"started_at": "2026-09-05T09:30:00+00:00", "report": {
                    "status": "advisory", "reviewed_by": ["codex"],
                    "findings": [dict(self.blocker("codex"), disposition="advisory")]}}]})
        rows = {row["reviewer"]: (row["fixed"], row["open"]) for row in self.doc()["accuracy"]["reviewers"]}
        self.assertEqual(rows, {"lane codex": (0, 1)})

    def test_a_repeat_first_raised_before_the_window_counts_nothing(self):
        """Lane review of build/sd-2446: a finding first raised 31 days ago and again 29 days ago counted as
        first raised in the window. Each stream is deduplicated whole before the date cutoff, lead and lane."""
        from sd_db.writes import record_state

        old, new = "2026-08-06T10:00:00+00:00", "2026-08-08T10:00:00+00:00"
        key = "review:v1:example/repo:build/sd-8"
        for stamp in (old, new):
            record_state(self.connection, "checkpoint", key=key, timestamp=stamp, body={
                "repository": "example/repo", "branch": "build/sd-8", "status": "blocking",
                "reviewed_by": ["codex"], "findings": [self.blocker("codex")]})
        record_state(self.connection, "checkpoint", key="ship:straddle", timestamp=new, body={
            "item": 7, "repository": "example/repo", "branch": "build/sd-9", "passes": [
                {"started_at": stamp, "report": {"status": "blocking", "reviewed_by": ["codex"],
                                                 "findings": [self.blocker("codex")]}} for stamp in (old, new)]})
        self.assertEqual(self.doc()["accuracy"]["reviewers"], [])

    def counts(self):
        return {row["reviewer"]: (row["fixed"], row["rejected"], row["open"])
                for row in self.doc()["accuracy"]["reviewers"]}

    def test_a_ruling_of_another_reviewers_finding_rejects_nothing(self):
        """Lead review of build/sd-2446 at 9408e79fa (reads.py:2047): rulings were keyed by path and summary
        alone, so a rebuttal of Claude's finding rejected Codex's. A ruling names its finding's backend."""
        from sd_db.writes import record_state

        day = "2026-09-05T10:00:00+00:00"
        record_state(self.connection, "checkpoint", key="review:v1:example/repo:build/sd-10", timestamp=day, body={
            "repository": "example/repo", "branch": "build/sd-10", "status": "blocking",
            "reviewed_by": ["codex"], "findings": [self.blocker("codex")]})
        record_state(self.connection, "checkpoint", key="ship-adjudication:lead:example-10", timestamp=day, body={
            "decision": "accepted", "proposal": {
                "bindings": {"repository": "example/repo", "branch": "build/sd-10", "source": "lead-review"},
                "findings": [{"response_disposition": "rebutted", "reason": "r", "raw_finding": self.blocker("claude")}]}})
        self.assertEqual(self.counts(), {"lead codex": (0, 0, 1)})

    def test_a_ruling_in_another_stream_rejects_nothing(self):
        """Lead review of build/sd-2446 at 9408e79fa (reads.py:2088): a lane prepare's ruling rejected the lead's
        finding on the same branch. A lane ruling holds its receipt's stream; a lead ruling the lead's."""
        from sd_db.writes import record_state

        day = "2026-09-05T10:00:00+00:00"
        record_state(self.connection, "checkpoint", key="ship:lane-11", timestamp=day, body={
            "item": 11, "repository": "example/repo", "branch": "build/sd-11", "passes": [
                {"started_at": "2026-09-05T09:00:00+00:00", "report": {
                    "status": "blocking", "reviewed_by": ["codex"], "findings": [self.blocker("codex")]}}]})
        record_state(self.connection, "checkpoint", key="review:v1:example/repo:build/sd-11", timestamp=day, body={
            "repository": "example/repo", "branch": "build/sd-11", "status": "blocking",
            "reviewed_by": ["codex"], "findings": [self.blocker("codex")]})
        record_state(self.connection, "checkpoint", key="ship-adjudication:lane-11", timestamp=day, body={
            "decision": "accepted", "proposal": {
                "bindings": {"repository": "example/repo", "branch": "build/sd-11", "item": 11},
                "findings": [{"response_disposition": "rebutted", "reason": "r", "raw_finding": self.blocker("codex")}]}})
        self.assertEqual(self.counts(), {"lane codex": (0, 1, 0), "lead codex": (0, 0, 1)})

    def test_the_newest_ruling_of_a_finding_decides(self):
        """sd:11352: an older rebuttal still counted after a newer accepted record gave the same finding
        another disposition; the newest record of it decides."""
        from sd_db.writes import record_state

        day = "2026-09-05T10:00:00+00:00"
        record_state(self.connection, "checkpoint", key="ship:ruled-13", timestamp=day, body={
            "item": 13, "repository": "example/repo", "branch": "build/sd-13", "passes": [
                {"started_at": "2026-09-05T09:00:00+00:00", "report": {
                    "status": "blocking", "reviewed_by": ["codex"], "findings": [self.blocker("codex")]}}]})
        bindings = {"repository": "example/repo", "branch": "build/sd-13", "item": 13}
        for disposition in ("rebutted", "fixed"):
            record_state(self.connection, "checkpoint", key="ship-adjudication:ruled-13", timestamp=day, body={
                "decision": "accepted", "proposal": {"bindings": bindings, "findings": [{
                    "response_disposition": disposition, "reason": "r", "raw_finding": self.blocker("codex")}]}})
        self.assertEqual(self.counts(), {"lane codex": (0, 0, 1)})

    def test_a_lane_blocker_filed_as_a_follow_up_counts_as_filed(self):
        """sd:15149: prepare clears a blocker it filed with a `rebutted` row, so `sd-review` holds its repeat
        back; the finding was right, so its reviewer is not charged a rejection. A carried one the same."""
        from sd_db.writes import record_state

        day = "2026-09-05T10:00:00+00:00"
        for index, mark in enumerate(("", "Carried from the review of 0123456789ab, same finding, file unchanged: ")):
            record_state(self.connection, "checkpoint", key=f"ship:filed-{index}", timestamp=day, body={
                "item": 14, "repository": "example/repo", "branch": f"build/sd-14-{index}", "passes": [
                    {"started_at": "2026-09-05T09:00:00+00:00", "report": {
                        "status": "blocking", "reviewed_by": ["codex"], "findings": [self.blocker("codex")]}}]})
            record_state(self.connection, "checkpoint", key=f"ship-adjudication:filed-{index}", timestamp=day, body={
                "decision": "accepted", "proposal": {
                    "bindings": {"repository": "example/repo", "branch": f"build/sd-14-{index}", "item": 14},
                    "findings": [{"response_disposition": "rebutted", "reason": f"{mark}filed as follow-up sd:99: why",
                                  "raw_finding": self.blocker("codex")}]}})
        [row] = self.doc()["accuracy"]["reviewers"]
        self.assertEqual((row["filed"], row["rejected"], row["open"]), (2, 0, 0))

    def test_a_repeat_whose_summary_carries_a_note_is_still_raised(self):
        """Lead review of build/sd-2446 at 9408e79fa (reads.py:2089): `sd-review` appends a bracketed note to a
        downgraded finding's summary, so the advisory repeat missed the key and counted as fixed."""
        from sd_db.writes import record_state

        day = "2026-09-05T10:00:00+00:00"
        for index, note in enumerate(("[advisory: no failing input or command cited]",
                                      "[downgraded: repeats a rebutted finding, no evidence cited]")):
            record_state(self.connection, "checkpoint", key=f"ship:noted-{index}", timestamp=day, body={
                "item": 12, "repository": "example/repo", "branch": f"build/sd-12-{index}", "passes": [
                    {"started_at": "2026-09-05T09:00:00+00:00", "report": {
                        "status": "blocking", "reviewed_by": ["codex"], "findings": [self.blocker("codex")]}},
                    {"started_at": "2026-09-05T09:30:00+00:00", "report": {
                        "status": "advisory", "reviewed_by": ["codex"], "findings": [dict(
                            self.blocker("codex", f"Empty input crashes {note}"), disposition="advisory")]}}]})
        self.assertEqual(self.counts(), {"lane codex": (0, 0, 2)})

    def test_two_blockers_sharing_a_place_are_two_and_one_fix_leaves_one_open(self):
        """sd:11369 (reads.py:2007): two blockers in one pass with one file and summary counted as one, so a
        later pass that still raised one of them showed the pair fixed. Each copy in a pass is its own."""
        from sd_db.writes import record_state

        day = "2026-09-05T10:00:00+00:00"
        twin = [self.blocker("codex"), dict(self.blocker("codex"), line=9)]
        record_state(self.connection, "checkpoint", key="ship:twins", timestamp=day, body={
            "item": 13, "repository": "example/repo", "branch": "build/sd-13", "passes": [
                {"started_at": "2026-09-05T09:00:00+00:00", "report": {
                    "status": "blocking", "reviewed_by": ["codex"], "findings": twin}},
                {"started_at": "2026-09-05T09:30:00+00:00", "report": {
                    "status": "blocking", "reviewed_by": ["codex"], "findings": twin[:1]}}]})
        self.assertEqual(self.counts(), {"lane codex": (1, 0, 1)})

    def test_a_failed_gate_keeps_the_completed_review_that_cleared_a_blocker(self):
        """sd:11369 (reads.py:2020): a pass whose review cleared but whose gate failed records `gate_failed`
        with `cleared_status`; it read as no review, so the blocker it cleared stayed open."""
        from sd_db.writes import record_state

        day = "2026-09-05T10:00:00+00:00"
        record_state(self.connection, "checkpoint", key="ship:gate", timestamp=day, body={
            "item": 14, "repository": "example/repo", "branch": "build/sd-14", "passes": [
                {"started_at": "2026-09-05T09:00:00+00:00", "report": {
                    "status": "blocking", "reviewed_by": ["codex"], "findings": [self.blocker("codex")]}},
                {"started_at": "2026-09-05T09:30:00+00:00", "report": {
                    "status": "gate_failed", "cleared_status": "clean", "reviewed_by": ["codex"],
                    "findings": []}}]})
        key = "review:v1:example/repo:build/sd-15"
        record_state(self.connection, "checkpoint", key=key, timestamp=day, body={
            "repository": "example/repo", "branch": "build/sd-15", "status": "blocking",
            "reviewed_by": ["claude"], "findings": [self.blocker("claude")]})
        record_state(self.connection, "checkpoint", key=key, timestamp=day, body={
            "repository": "example/repo", "branch": "build/sd-15", "status": "gate_failed",
            "cleared_status": "clean", "reviewed_by": ["claude"]})
        self.assertEqual(self.counts(), {"lane codex": (1, 0, 0), "lead claude": (1, 0, 0)})

    def test_a_rebuttal_the_gate_reopened_rejects_nothing(self):
        """sd:11369 (reads.py:2099): a rebuttal that no longer held, so a later pass raised its blocker again,
        still showed the finding rejected. A ruling counts only while no later pass blocks on it again."""
        from sd_db.writes import record_state

        ruled = "2026-09-05T09:15:00+00:00"
        record_state(self.connection, "checkpoint", key="ship-adjudication:reopened", timestamp=ruled, body={
            "decision": "accepted", "proposal": {
                "bindings": {"repository": "example/repo", "branch": "build/sd-16", "item": 16},
                "findings": [{"response_disposition": "rebutted", "reason": "r", "raw_finding": self.blocker("codex")}]}})
        record_state(self.connection, "checkpoint", key="ship-adjudication:held", timestamp=ruled, body={
            "decision": "accepted", "proposal": {
                "bindings": {"repository": "example/repo", "branch": "build/sd-17", "item": 17},
                "findings": [{"response_disposition": "rebutted", "reason": "r", "raw_finding": self.blocker("codex")}]}})
        for name, last in (("reopened", "blocking"), ("held", "advisory")):
            record_state(self.connection, "checkpoint", key=f"ship:{name}", timestamp="2026-09-05T10:00:00+00:00",
                         body={"item": 16, "repository": "example/repo", "branch": f"build/{name}", "passes": [
                             {"started_at": "2026-09-05T09:00:00+00:00", "report": {
                                 "status": "blocking", "reviewed_by": ["codex"], "findings": [self.blocker("codex")]}},
                             {"started_at": "2026-09-05T09:30:00Z", "report": {
                                 "status": last, "reviewed_by": ["codex"],
                                 "findings": [dict(self.blocker("codex"), disposition=last)]}}]})
        self.assertEqual(self.counts(), {"lane codex": (0, 1, 1)})

    def test_a_surviving_twin_reopens_one_rebuttal_not_its_siblings(self):
        """sd:11369 lane review (reads.py:2241): two blockers at one place, both rebutted; a later pass that
        blocks there once reopened both rulings, so the twin no pass raised again read as fixed."""
        from sd_db.writes import record_state

        twin = [self.blocker("codex"), dict(self.blocker("codex"), line=9)]
        record_state(self.connection, "checkpoint", key="ship-adjudication:twins", timestamp=(
            "2026-09-05T09:15:00+00:00"), body={"decision": "accepted", "proposal": {
                "bindings": {"repository": "example/repo", "branch": "build/sd-18", "item": 18},
                "findings": [{"response_disposition": "rebutted", "reason": "r", "raw_finding": row}
                             for row in twin]}})
        record_state(self.connection, "checkpoint", key="ship:twins", timestamp="2026-09-05T10:00:00+00:00",
                     body={"item": 18, "repository": "example/repo", "branch": "build/sd-18", "passes": [
                         {"started_at": "2026-09-05T09:00:00+00:00", "report": {
                             "status": "blocking", "reviewed_by": ["codex"], "findings": twin}},
                         {"started_at": "2026-09-05T09:30:00+00:00", "report": {
                             "status": "blocking", "reviewed_by": ["codex"], "findings": twin[:1]}}]})
        self.assertEqual(self.counts(), {"lane codex": (0, 1, 1)})

    def test_a_blocker_two_providers_raise_is_not_fixed_when_their_order_flips(self):
        """sd:11410 (reads.py:2128): `sd-review` merges one finding two providers raise and keeps the first
        backend; with the order reversed in the next pass, the first pass's finding read as fixed. Every
        provider that raised it (`backends`) still raises it, so it stays open and counts once."""
        from sd_db.writes import record_state

        day = "2026-09-05T10:00:00+00:00"
        both = ["codex", "claude"]
        record_state(self.connection, "checkpoint", key="ship:flipped", timestamp=day, body={
            "item": 18, "repository": "example/repo", "branch": "build/sd-18", "passes": [
                {"started_at": "2026-09-05T09:00:00+00:00", "report": {
                    "status": "blocking", "reviewed_by": both,
                    "findings": [dict(self.blocker("codex"), backends=both)]}},
                {"started_at": "2026-09-05T09:30:00+00:00", "report": {
                    "status": "blocking", "reviewed_by": both[::-1],
                    "findings": [dict(self.blocker("claude"), backends=both[::-1])]}}]})
        self.assertEqual(self.counts(), {"lane codex": (0, 0, 1)})

    def test_a_merged_blocker_one_provider_still_raises_is_not_fixed_by_the_others_clean_pass(self):
        """sd:11369 lane review (reads.py:2254, :2263): Codex and Claude raise one blocker, Claude alone
        repeats it, then Codex passes clean. The fix check read Codex alone, so the finding read fixed
        while Claude's newest pass still raised it."""
        from sd_db.writes import record_state

        both = ["codex", "claude"]
        record_state(self.connection, "checkpoint", key="ship:merged", timestamp="2026-09-05T10:00:00+00:00",
                     body={"item": 19, "repository": "example/repo", "branch": "build/sd-19", "passes": [
                         {"started_at": "2026-09-05T09:00:00+00:00", "report": {
                             "status": "blocking", "reviewed_by": both,
                             "findings": [dict(self.blocker("codex"), backends=both)]}},
                         {"started_at": "2026-09-05T09:20:00+00:00", "report": {
                             "status": "blocking", "reviewed_by": both, "findings": [self.blocker("claude")]}},
                         {"started_at": "2026-09-05T09:40:00+00:00", "report": {
                             "status": "clean", "reviewed_by": ["codex"], "findings": []}}]})
        self.assertEqual(self.counts(), {"lane codex": (0, 0, 1)})

    def test_a_shared_blocker_a_failed_reader_still_raises_is_not_fixed(self):
        """sd:12581: codex and agy raise one blocker. Next pass codex drops it; agy's answer fails (unlocated or
        partial), so it is not in `reviewed_by`, yet its kept blocker is in the findings. The fix check read
        only readers in `reviewed_by`, so the blocker read fixed while agy still reported it."""
        from sd_db.writes import record_state

        both = ["codex", "agy"]
        record_state(self.connection, "checkpoint", key="ship:failed", timestamp="2026-09-05T10:00:00+00:00",
                     body={"item": 20, "repository": "example/repo", "branch": "build/sd-20", "passes": [
                         {"started_at": "2026-09-05T09:00:00+00:00", "report": {
                             "status": "blocking", "reviewed_by": both,
                             "findings": [dict(self.blocker("codex"), backends=both)]}},
                         {"started_at": "2026-09-05T09:20:00+00:00", "report": {
                             "status": "blocking", "reviewed_by": ["codex"], "findings": [self.blocker("agy")]}}]})
        self.assertEqual(self.counts(), {"lane codex": (0, 0, 1)})

    def test_a_pass_a_reader_failed_proves_no_fix_of_its_blocker(self):
        """sd:12581 review: a pass whose reader is not in `reviewed_by` (failed, partial, oversized) read no fix.
        Counting every pass a provider raised a row in as a read let its unrelated finding mark its own earlier
        blocker fixed; a later failed pass that raises the blocker again keeps it open."""
        from sd_db.writes import record_state

        other = dict(self.blocker("codex"), path="other.py", summary="another defect")
        cases = (
            # codex raises the blocker; its next answer fails with another finding: no fix
            ([(["codex"], [self.blocker("codex")]), ([], [other])], (0, 0, 2)),
            # codex reads a fix, then a failed answer raises the blocker again: still open
            ([(["codex"], [self.blocker("codex")]), (["codex"], []), ([], [self.blocker("codex")])], (0, 0, 1)),
            # a failed answer between, then a clean read: fixed
            ([(["codex"], [self.blocker("codex")]), ([], [other]), (["codex"], [])], (2, 0, 0)),
        )
        for passes, expected in cases:
            with self.subTest(passes=len(passes), expected=expected):
                self.connection.execute("DELETE FROM state")
                record_state(self.connection, "checkpoint", key="ship:failed-reader",
                             timestamp="2026-09-05T10:00:00+00:00",
                             body={"item": 21, "repository": "example/repo", "branch": "build/sd-21", "passes": [
                                 {"started_at": f"2026-09-05T09:{10 * at:02d}:00+00:00", "report": {
                                     "status": "blocking" if rows else "clean", "reviewed_by": readers,
                                     "findings": rows}} for at, (readers, rows) in enumerate(passes)]})
                self.assertEqual(self.counts(), {"lane codex": expected})

    def test_a_rebuttal_of_one_twin_covers_that_copy_alone(self):
        """sd:11369 lane review (reads.py:2207, :2241): twins at lines 5 and 9 share backend and summary.
        Line 5 is rebutted; a later pass raises line 9 alone. The ruling dropped the line, so it covered
        both twins and the line-9 copy read fixed. A ruling covers the copy at its own line."""
        from sd_db.writes import record_state

        twin = [dict(self.blocker("codex"), path="x.py", line=5), dict(self.blocker("codex"), path="x.py", line=9)]
        # the lines the later pass raises: (fixed, rejected, open)
        for later, expected in (((9,), (0, 1, 1)), ((5,), (1, 0, 1)), ((), (1, 1, 0))):
            with self.subTest(later=later):
                self.connection.execute("DELETE FROM state")
                record_state(self.connection, "checkpoint", key="ship-adjudication:one-twin", timestamp=(
                    "2026-09-05T09:15:00+00:00"), body={"decision": "accepted", "proposal": {
                        "bindings": {"repository": "example/repo", "branch": "build/sd-20", "item": 20},
                        "findings": [{"response_disposition": "rebutted", "reason": "r", "raw_finding": twin[0]}]}})
                record_state(self.connection, "checkpoint", key="ship:one-twin", timestamp="2026-09-05T10:00:00Z",
                             body={"item": 20, "repository": "example/repo", "branch": "build/sd-20", "passes": [
                                 {"started_at": "2026-09-05T09:00:00+00:00", "report": {
                                     "status": "blocking", "reviewed_by": ["codex"], "findings": twin}},
                                 {"started_at": "2026-09-05T09:30:00+00:00", "report": {
                                     "status": "blocking" if later else "clean", "reviewed_by": ["codex"],
                                     "findings": [row for row in twin if row["line"] in later]}}]})
                self.assertEqual(self.counts(), {"lane codex": expected})

    def test_a_failed_read_is_the_parts_error(self):
        with mock.patch.object(reads, "reviewer_accuracy", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual(self.doc()["accuracy"], {"error": "OperationalError: database is locked"})


class TheObserved(Fixture):
    """sd:16702: the week's recorded review passes and code deliveries. NOW ends the week at 2026-09-06 12:00."""

    BRANCH = "review:v1:example/alpha:build/sd-1"

    def record(self, key, body, at="2026-09-05T10:00:00+00:00"):
        from sd_db.writes import record_state

        record_state(self.connection, "checkpoint", key=key, timestamp=at, body=body)

    def closed(self, reason, at="2026-09-03T10:00:00Z", *comments):
        made = self.item("Closed", kind="task", status="in_progress")
        for body in comments:
            add_note(self.connection, made, "comment", body)
        workflow.change_status(self.connection, made, "done", who="sd-ship", reason=reason)
        self.connection.execute("UPDATE note SET timestamp = ? WHERE item = ?", (at, made))
        self.connection.commit()
        return made

    def counts(self):
        found = self.doc()["observed"]
        self.assertEqual(found["error"], "")
        return {key: value for key, value in found.items() if type(value) is int}

    def test_lead_and_lane_passes_count_once_each_and_only_when_completed(self):
        self.record(self.BRANCH, {"status": "blocking", "findings": []})
        self.record(self.BRANCH, {"status": "clean"}, "2026-08-30T11:59:59+00:00")  # before the week
        self.record(self.BRANCH, {"status": "clean"}, "2026-09-06T12:00:00+00:00")  # after it
        # The build run's settled record restates the blocking pass above: one review, two rows.
        self.record(self.BRANCH, {"status": "advisory", "settled_by": "build run r1"}, "2026-09-05T10:05:00+00:00")
        self.record(f"{self.BRANCH}:early", {"status": "clean", "findings": []})  # the lane's own, ahead of its turn
        self.record("review:v1:example/alpha:build/sd-2", ["not a record"])
        passes = [{"started_at": "2026-09-05T09:00:00+00:00", "report": {"status": "blocking", "findings": []}},
                  {"started_at": "2026-08-01T09:00:00+00:00", "report": {"status": "clean", "findings": []}},
                  {"started_at": "2026-09-05T09:10:00+00:00", "report": {"status": "refused", "findings": []}},
                  {"started_at": "2026-09-05T09:20:00+00:00"}]
        again = [{"started_at": "2026-09-05T08:00:00+00:00", "report": {"status": "clean", "findings": []}}]
        for _save in range(2):  # a receipt is saved whole at each step: its newest row alone counts
            self.record("ship:one", {"item": 7, "passes": passes, "superseded_reviews": [{"passes": again}]})
        found = self.counts()
        self.assertEqual((found["lead_review_passes"], found["lane_review_passes"]), (1, 3))

    def test_a_build_is_a_review_attempt_only_in_the_reviewer_role(self):
        from sd_db.writes import create_build

        item = self.item("Built", kind="task")
        for role in ("author", "reviewer"):
            build = create_build(self.connection, item=item, role=role, status="done", lane="parallel")
            self.connection.execute("UPDATE build SET ended = '2026-09-03T10:00:00Z' WHERE id = ?", (build,))
        self.connection.commit()
        found = self.counts()
        self.assertEqual([found[key] for key in ("finished_review_attempts", "lead_review_passes", "lane_review_passes")], [1, 0, 0])

    def test_an_item_is_delivered_once_by_its_evidence_and_never_by_a_manual_close(self):
        sha, url = "a" * 40, "https://github.com/example/alpha/pull/7"
        both = self.closed(f"delivered at {sha} on origin/main", "2026-09-03T10:00:00Z",
                           f"Code delivery {url} at {sha}", f"Code delivery {url} at {'b' * 40}")
        # Its next landing, as the kept week ends minutes before the read: the one inside still counts.
        add_note(self.connection, both, "comment", f"Code delivery {url} at {'d' * 40}")
        self.connection.execute("UPDATE note SET timestamp = ? WHERE item = ? AND body LIKE ?", (NOW, both, f"%{'d' * 40}"))
        slice_ = self.item("A slice, still open", kind="task", status="in_progress")
        add_note(self.connection, slice_, "comment", f"Code delivery {url} at {'c' * 40}")
        self.connection.execute("UPDATE note SET timestamp = '2026-09-04T10:00:00Z' WHERE item = ?", (slice_,))
        self.closed("no longer needed")
        self.closed(f"duplicate, never delivered at {sha}")
        for outside in ("2026-08-30T11:59:59Z", NOW):
            self.closed(f"delivered at {sha} on origin/main", outside)
        self.assertEqual([self.counts()[key] for key in ("delivered_items", "shipped_items")], [2, 0])
        # A shipment is the explicit date alone: a publication has one and no merge; a delivered item may have both.
        for item in (both, self.item("Published")):
            self.connection.execute("UPDATE item SET shipped_at = '2026-09-03T10:00:00Z' WHERE id = ?", (item,))
        self.connection.commit()
        self.assertEqual([self.counts()[key] for key in ("delivered_items", "shipped_items")], [2, 2])


class TheShares(Fixture):
    """sd:12591: repeat blockers, the person-merged share and the shareable snapshot, each from fixture rows with a
    known answer. NOW is 2026-09-06, so the 30 days start 2026-08-07."""

    def blocker(self, summary, backend="codex", path="src.py"):
        return {"path": path, "line": 3, "severity": "high", "summary": summary, "backend": backend,
                "disposition": "blocking"}

    def receipt(self, key, passes, *, day="2026-09-05T10:00:00+00:00", repository="example/alpha", item=7):
        from sd_db.writes import record_state

        record_state(self.connection, "checkpoint", key=key, timestamp=day, body={
            "item": item, "repository": repository, "branch": f"build/sd-{item}", "passes": [
                {"started_at": at, "report": report} for at, report in passes]})

    def pull(self, repo, number, branch, merged_at, title="A pull"):
        self.connection.execute(
            "INSERT INTO shadow(tracker, repo, url, number, kind, title, state, author, first_seen, last_seen, merged_at,"
            " branch) VALUES ('github', ?, ?, ?, 'pull', ?, 'merged', 'operator', ?, ?, ?, ?)",
            (repo, f"https://example.test/{repo}/pull/{number}", number, title, merged_at, merged_at, merged_at, branch))
        self.connection.commit()

    def entry(self, key, **body):
        self.connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                                (f"lane:v1:{body['repository']}:{key}", NOW, json.dumps(body)))
        self.connection.commit()

    def test_one_of_three_blocking_rounds_repeats_an_earlier_blocker(self):
        self.receipt("ship:one", [
            ("2026-09-05T09:00:00+00:00", {"status": "blocking", "findings": [self.blocker("Empty input crashes")]}),
            # the same blocker, raised by another provider, beside a new one: a repeat
            ("2026-09-05T09:10:00+00:00", {"status": "blocking", "reviewed_by": ["codex", "claude"], "findings": [
                self.blocker("Empty input crashes", backend="claude"), self.blocker("Stale head")]}),
            ("2026-09-05T09:20:00+00:00", {"status": "blocking", "findings": [self.blocker("Timeout", path="b.py")]}),
            ("2026-09-05T09:30:00+00:00", {"status": "clean", "reviewed_by": ["codex"], "findings": []})])
        found = self.doc()["repeats"]
        self.assertEqual((found["error"], found["rounds"], found["repeated"], found["share"]), ("", 3, 1, 0.3333))

    def test_a_repeat_of_a_blocker_before_the_window_counts_but_the_old_round_does_not(self):
        self.receipt("ship:two", [
            ("2026-07-01T09:00:00+00:00", {"status": "blocking", "findings": [self.blocker("Old crash")]}),
            ("2026-09-01T09:00:00+00:00", {"status": "blocking", "findings": [self.blocker("Old crash")]})])
        found = self.doc()["repeats"]
        self.assertEqual((found["rounds"], found["repeated"], found["share"]), (1, 1, 1.0))

    def test_no_blocking_round_has_no_share(self):
        self.assertEqual(self.doc()["repeats"], {"error": "", "days": 30, "rounds": 0, "repeated": 0, "share": None})

    def test_one_of_three_lane_repository_pulls_was_merged_by_a_person(self):
        self.entry("a", repository="example/alpha", status="merged", branch="build/sd-1")
        self.entry("b", repository="example/alpha", status="merged", branch="build/sd-2",
                   train_landing={"status": "merged", "pull": 12})
        self.entry("c", repository="example/alpha", status="failed", branch="fix/hand")
        self.connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                                ("lane:v1:example/alpha:bad", NOW, "not json"))
        self.pull("Example/Alpha", 10, "build/sd-1", "2026-09-01T10:00:00Z")
        self.pull("example/alpha", 12, "train/2026-09-02", "2026-09-02T10:00:00Z")
        self.pull("example/alpha", 13, "fix/hand", "2026-09-03T10:00:00Z")      # a person merged it
        self.pull("example/alpha", 14, "fix/old", "2026-07-03T10:00:00Z")       # before the window
        self.pull("other/repo", 5, "fix/elsewhere", "2026-09-03T10:00:00Z")     # no lane serves it
        found = self.doc()["merges"]
        self.assertEqual((found["error"], found["merged"], found["by_person"], found["share"], found["unread"]),
                         ("", 3, 1, 0.3333, 1))

    def test_retention_expiring_a_repository_s_lane_history_keeps_its_manual_merges_in_the_share(self):
        """sd:13584: the share reads which repositories the lane serves from the lane entries. Retention expired a
        repository's last entry, and that repository's recent manual merges left the share. Its newest entry stays."""
        from sd_db import retention

        done = self.item("Landed long ago", kind="task", repo=self.repo())
        workflow.change_status(self.connection, done, "done", who="test")
        self.connection.execute(
            "INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', 'lane:v1:example/alpha:old', ?, ?)",
            ("2026-01-01T10:00:00Z", json.dumps({"id": "old", "repository": "example/alpha", "item": done,
                                                 "status": "merged", "branch": "build/sd-1"})))
        self.pull("example/alpha", 13, "fix/hand", "2026-09-03T10:00:00Z")      # a person merged it, in the window
        before = metrics_screen.person_merged(self.connection, now=NOW)
        self.assertEqual((before["merged"], before["by_person"], before["share"]), (1, 1, 1.0))
        retention.drop_closed_keys(self.connection, now=datetime.datetime(2026, 9, 6, 12, tzinfo=datetime.UTC))
        self.assertEqual(metrics_screen.person_merged(self.connection, now=NOW), before)

    def test_a_branch_named_by_substring_is_no_lane_merge(self):
        self.entry("a", repository="example/alpha", status="merged", branch="build/sd-1")
        self.pull("example/alpha", 10, "build/sd-10", "2026-09-01T10:00:00Z")
        self.assertEqual(self.doc()["merges"]["by_person"], 1)

    def test_a_lane_merge_between_the_two_reads_is_not_a_persons(self):
        """Review of build/sd-4171, class two reads at two moments: the lane entries were read, then the pull
        requests. A lane merge landing between them showed its pull request merged and no lane entry naming it, so a
        person merged it. Both are read in one transaction now: the late merge is in neither."""
        from sd_db import connect

        self.entry("a", repository="example/alpha", status="merged", branch="build/sd-1")
        other = connect(self.path)
        self.addCleanup(other.close)
        real = reads.merged_pulls

        def late(connection, since):
            other.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)", (
                "lane:v1:example/alpha:late", NOW, json.dumps({"repository": "example/alpha", "status": "merged",
                                                              "branch": "build/sd-9"})))
            other.execute(
                "INSERT INTO shadow(tracker, repo, url, number, kind, title, state, author, first_seen, last_seen,"
                " merged_at, branch) VALUES ('github', 'example/alpha', 'https://example.test/p/9', 9, 'pull', 't',"
                " 'merged', 'operator', ?, ?, ?, 'build/sd-9')", (NOW, NOW, "2026-09-05T10:00:00Z"))
            other.commit()
            return real(connection, since)

        with mock.patch.object(reads, "merged_pulls", side_effect=late):
            found = metrics_screen.person_merged(self.connection, now=NOW)
        self.assertEqual((found["merged"], found["by_person"]), (0, 0))

    def test_the_snapshot_names_nothing_of_a_personal_repository(self):
        from sd_db import writes

        writes.set_setting(self.connection, "dashboard.realms", "realm|work|Work|/srv/client/*\n")
        work = self.item("Work item title", repo=self.repo("/srv/client/example"))
        own = self.item("Secret plan title", repo=self.repo("/home/operator/secret-plans"))
        for item, repository, number, title in ((work, "client/example", 31, "Work pull"),
                                                (own, "operator/secret-plans", 4242, "Secret pull title")):
            self.entry(f"e{item}", repository=repository, status="merged", branch=f"build/sd-{item}", item=item,
                       title=f"Item {item}")
            self.pull(repository, number, f"build/sd-{item}", "2026-09-02T10:00:00Z", title=title)
            self.receipt(f"ship:{repository}", [
                ("2026-09-05T09:00:00+00:00", {"status": "blocking", "findings": [
                    self.blocker(f"Crash in {repository}", path=f"{repository}/x.py")]})],
                repository=repository, item=item)
        from types import SimpleNamespace

        read = next(each for each in metrics_page(self).api if each.path == "/api/metrics/snapshot").read
        assert read is not None
        snap = read(SimpleNamespace(parameters={}, connection=self.connection, now=NOW))
        text = json.dumps(snap)
        for leak in ("secret-plans", "Secret plan title", "Secret pull title", "4242", f"sd:{own}", "operator/",
                     "/home/"):
            self.assertNotIn(leak, text)
        self.assertEqual((snap["repeat_blockers"]["rounds"], snap["person_merged"]["merged"]), (2, 2))
        self.assertEqual(snap["kind"], "sd metrics snapshot")
        self.assertEqual(read(SimpleNamespace(parameters={"x": ["1"]}, connection=self.connection, now=NOW))[0], 400)

    def test_the_page_draws_both_lines_and_saves_the_snapshot_locally(self):
        html = (PLUGIN / "metrics.html").read_text(encoding="utf-8")
        for name in ("share-line", "snapshot-save"):
            self.assertIn(f'id="{name}"', html)
        self.assertIn("getJSON('/api/metrics/snapshot')", METRICS_JS)
        self.assertIn("a.download = name", METRICS_JS)
        self.assertNotIn("post('/api/metrics/snapshot'", METRICS_JS)


class TheBillSplit(Fixture):
    """sd:12604: with dashboard.metrics_bill_split on, each bill's month as work, personal and unassigned dollars."""

    def spent(self, title, usd, *, bill="capped", repo=None, area=None, at="2026-09-03T10:00:00Z"):
        from sd_db.writes import create_build

        made = self.item(title, kind="task", repo=repo)
        if area:
            self.connection.execute("UPDATE item SET fields = ? WHERE id = ?", (json.dumps({"area": area}), made))
        lead = create_build(self.connection, item=made, role="author", status="done", lane="parallel")
        self.cost("run", at, provider="kimi", bill=bill, role="author", build=lead, usd=usd)

    def seed(self):
        from sd_db import writes

        writes.set_setting(self.connection, "dashboard.realms", "realm|acme|Acme|/srv/client/*\n")
        self.work_area("acme")
        self.spent("Work change", 6.5, repo=self.repo("/srv/client/example"))
        self.spent("Vault chore", 1.25, area="home")
        self.spent("Notes", 0.5, area="research")
        self.spent("Unknown cost", None, repo="/srv/client/example")
        self.spent("Last month", 40, repo="/srv/client/example", at="2026-08-20T10:00:00Z")
        # No build: the row's own repo places it.
        self.cost("bound", "2026-09-04T10:00:00Z", provider="kimi", bill="capped", role="reviewer",
                  repo="/srv/client/other", usd=2)

    def test_off_by_default_the_page_reads_no_split(self):
        self.seed()
        self.assertIsNone(self.doc()["usage"]["split"])
        from sd_db import writes

        writes.set_setting(self.connection, metrics_screen.SPLIT_KEY, "off")
        self.assertIsNone(self.doc()["usage"]["split"])

    def test_on_each_bill_splits_by_the_area_rule_and_adds_up_to_its_spend(self):
        from sd_db import writes

        self.seed()
        writes.set_setting(self.connection, metrics_screen.SPLIT_KEY, "on")
        doc = self.doc()
        split = doc["usage"]["split"]
        self.assertEqual((split["error"], split["month"], split["realms"]), ("", "2026-09", "read"))
        # The fixture's $80 kimi row names no build and no repo: unassigned.
        self.assertEqual(split["bills"]["capped"], {"work": 8.5, "personal": 1.75, "unassigned": 80.0})
        self.assertEqual(split["bills"]["plan"], {"work": 0.0, "personal": 0.0, "unassigned": 0.0})
        for bill in doc["usage"]["bills"]:
            with self.subTest(bill=bill["name"]):
                self.assertAlmostEqual(sum(split["bills"][bill["name"]].values()), bill["spent"], places=6)

    def test_with_no_realms_row_a_repo_rows_spend_is_personal_not_unknown(self):
        """sd:15863: a realm row never set names no realm, so a repo row's spend is the personal share."""
        from sd_db import writes

        self.spent("A change", 3, repo=self.repo("/srv/client/example"))
        writes.set_setting(self.connection, metrics_screen.SPLIT_KEY, "on")
        split = self.doc()["usage"]["split"]
        self.assertEqual((split["error"], split["realms"]), ("", "missing"))
        self.assertEqual((split["bills"]["capped"]["personal"], split["bills"]["capped"]["work"]), (3, 0.0))

    def test_a_past_month_splits_that_month(self):
        from sd_db import writes

        self.seed()
        writes.set_setting(self.connection, metrics_screen.SPLIT_KEY, "on")
        split = metrics_screen.document(self.connection, now=NOW, month="2026-08")["usage"]["split"]
        self.assertEqual(split["bills"], {"capped": {"work": 40.0, "personal": 0.0, "unassigned": 0.0}})

    def test_a_realm_list_that_did_not_read_is_the_splits_error(self):
        from sd_dashboard import places
        from sd_db import writes

        self.seed()
        writes.set_setting(self.connection, metrics_screen.SPLIT_KEY, "on")
        with mock.patch.object(places, "realms", return_value={"state": "error", "problems": ["locked"], "list": []}):
            split = self.doc()["usage"]["split"]
        self.assertEqual(split, {"error": "the realm list did not read: locked", "bills": {}})

    def test_a_plugin_that_did_not_read_is_the_splits_error_never_personal_spend(self):
        """sd:16132 review: a skipped plugin's area has no known type or repos, and its spend read as Personal."""
        from sd_db import writes

        self.spent("Work change", 6.5, repo=self.repo("/srv/client/example"))
        for skipped, named in (((("", "sd plugin list exited 1: no"),), "sd plugin list exited 1: no"),
                               ((("acme", "its manifest does not read"), ("lab", "old")), "acme: its manifest does not read; lab: old")):
            with self.subTest(named=named):
                self.unread_plugins(*skipped)
                writes.set_setting(self.connection, metrics_screen.SPLIT_KEY, "on")
                usage = self.doc()["usage"]
                self.assertIn(named, usage["split"]["error"])
                self.assertNotIn("bills", usage["split"])
                self.assertEqual(usage["error"], "", "the bills themselves still read")
                writes.set_setting(self.connection, metrics_screen.SPLIT_KEY, "off")
                self.assertIsNone(self.doc()["usage"]["split"], "a split that is off has nothing to fail")

    def test_a_kept_usage_snapshot_keeps_its_own_split_so_the_two_add_up(self):
        """Review of build/sd-4171: the split was read live beside a kept, older usage month, so a cost row written
        after the snapshot showed in the split and not in the bill's total. Both come from one read now."""
        from sd_db import writes

        self.seed()
        writes.set_setting(self.connection, metrics_screen.SPLIT_KEY, "on")
        kept = {name: metrics_screen.slow(self.connection, name, now=NOW) for name in metrics_screen.SLOW}
        self.spent("After the snapshot", 50, repo="/srv/client/example")  # a row the kept month has not read
        doc = metrics_screen.document(self.connection, now=NOW, kept=kept.__getitem__)
        for bill in doc["usage"]["bills"]:
            with self.subTest(bill=bill["name"]):
                self.assertAlmostEqual(sum(doc["usage"]["split"]["bills"][bill["name"]].values()), bill["spent"],
                                       places=6)
        self.assertNotIn("split", doc, "no live split beside the kept month")
        self.assertEqual(doc["usage"]["split"]["bills"]["capped"]["work"], 8.5)

    def test_a_failed_split_leaves_the_month_read(self):
        from sd_db import writes

        self.seed()
        writes.set_setting(self.connection, metrics_screen.SPLIT_KEY, "on")
        with mock.patch.object(reads, "bill_area_rows", side_effect=sqlite3.OperationalError("database is locked")):
            found = self.doc()["usage"]
        self.assertEqual(found["error"], "")
        self.assertEqual(found["split"], {"error": "OperationalError: database is locked"})

    def test_the_page_draws_the_split_of_the_month_it_shows(self):
        self.assertIn("DOC?.usage?.split", METRICS_JS)
        self.assertNotRegex(METRICS_JS, r"DOC\??\.split")
        self.assertIn("u.split?.error", METRICS_JS)

    def test_the_setting_is_the_pages_own_and_the_bars_draw_the_split(self):
        self.assertEqual([(row.key, row.pattern) for row in metrics_page(self).settings], [(metrics_screen.SPLIT_KEY, "on|off")])
        self.assertIn("splitLine(b.name)", METRICS_JS)
        self.assertIn("Work and personal split not read", METRICS_JS)


class TheAreaWeeks(Fixture):
    """sd:11194: per week, the last eight, the items delivered and the dollars spent in each area."""

    def shipped(self, title, *, repo=None, area=None, at="2026-09-03T10:00:00Z", usd=None):
        from sd_db.writes import create_build

        made = self.item(title, kind="task", repo=repo)
        self.connection.execute("UPDATE item SET shipped_at = ?, fields = ? WHERE id = ?",
                                (at, json.dumps({"area": area}) if area else None, made))
        if usd is not None:
            lead = create_build(self.connection, item=made, role="author", status="done", lane="parallel")
            self.cost("run", at, role="author", build=lead, usd=usd)
        self.connection.commit()
        return made

    def test_a_work_repo_item_and_an_untyped_areas_item_land_in_their_own_columns(self):
        from sd_db import writes

        writes.set_setting(self.connection, "dashboard.realms", "realm|acme|Acme|/srv/client/*\n")
        self.work_area("acme")
        self.shipped("Work change", repo=self.repo("/srv/client/example"), usd=6.5)
        self.shipped("Vault chore", area="home", usd=1.25)
        self.shipped("Old work", repo="/srv/client/example", at="2026-06-01T10:00:00Z", usd=99)
        found = self.doc()["areas"]
        self.assertEqual((found["error"], found["areas"]), ("", ["work", "personal", "research"]), "no area of a plugin has a column of its own (sd:16355)")
        self.assertEqual([week["week"] for week in found["weeks"]][-2:], ["2026-08-24", "2026-08-31"])
        self.assertEqual(len(found["weeks"]), 8)
        week = found["weeks"][-1]["areas"]
        self.assertEqual(week["work"], {"items": 1, "usd": 6.5, "unknown": 0})
        self.assertEqual(week["personal"], {"items": 1, "usd": 1.25, "unknown": 0})
        self.assertEqual(week["research"], {"items": 0, "usd": 0.0, "unknown": 0})
        self.assertEqual(sum(w["areas"]["work"]["usd"] for w in found["weeks"]), 6.5, "a week past the eight is out")

    def test_with_no_realms_row_a_repo_row_is_personals_not_unknown(self):
        """sd:15863: a realm row never set names no realm, so a repo's item and its cost are Personal's."""
        self.shipped("A change", repo=self.repo("/srv/client/example"), usd=6.5)
        found = self.doc()["areas"]
        self.assertEqual((found["error"], found["realms"]), ("", "missing"))
        self.assertEqual(found["weeks"][-1]["areas"]["personal"], {"items": 1, "usd": 6.5, "unknown": 0})

    def test_a_plugin_that_did_not_read_is_the_areas_error_never_personals_items(self):
        """sd:16132 review: a skipped plugin's area has no known type or repos, and its items read as Personal."""
        self.shipped("Work change", repo=self.repo("/srv/client/example"), usd=6.5)
        for skipped, named in ((("", "sd plugin list exited 1: no"), "sd plugin list exited 1: no"),
                               (("acme", "its manifest does not read"), "acme: its manifest does not read")):
            with self.subTest(named=named):
                self.unread_plugins(skipped)
                found = self.doc()["areas"]
                self.assertIn(named, found["error"])
                self.assertNotIn("weeks", found)

    def test_a_repo_list_that_did_not_read_is_the_areas_error_never_personals_items(self):
        """sd:16485: one plugin's unread repo list drops every area's rules, so a work item and its spend read as Personal."""
        from sd_dashboard import places, setting_rows
        from sd_db import writes

        writes.set_setting(self.connection, "dashboard.realms", "realm|acme|Acme|/srv/client/*\n")
        self.work_area("acme")
        self.shipped("Work change", repo=self.repo("/srv/client/example"), usd=6.5)
        why = "board.repos did not read: locked"
        for unread in (mock.patch.object(places, "plugin_repos", return_value={"board": why}),
                       mock.patch.object(setting_rows, "text", return_value=(None, "dashboard.realms", why))):
            with self.subTest(unread=unread.attribute), unread:
                self.assertEqual(self.doc()["areas"], {"error": f"the realm list did not read: {why}"})

    def test_a_run_of_unknown_cost_is_counted_never_read_as_zero(self):
        """sd:11368: a cost row with no dollars made its area read $0, as if the run were free."""
        from sd_db.writes import create_build

        made = self.shipped("Unknown cost", area="home", usd=2.0)
        lead = create_build(self.connection, item=made, role="author", status="done", lane="parallel")
        self.cost("run", "2026-09-03T11:00:00Z", role="author", build=lead, usd=None)
        self.cost("run", "2026-09-03T11:00:00Z", role="author", usd=None)
        found = self.doc()["areas"]["weeks"][-1]
        self.assertEqual(found["areas"]["personal"], {"items": 1, "usd": 2.0, "unknown": 1})
        self.assertEqual(found["unplaced_unknown"], 1)
        self.assertIn("unknown", METRICS_JS[METRICS_JS.index("function areas()"):METRICS_JS.index("function reviews()")])
        self.assertIn("costUnknown", METRICS_JS)

    def test_a_partly_read_realm_list_says_its_rules_still_placed_rows(self):
        """sd:11368: a partial list placed repos, and the note said no repo row was work or research."""
        areas = METRICS_JS[METRICS_JS.index("function areas()"):METRICS_JS.index("function reviews()")]
        self.assertIn("A.realms === 'partial'", areas)
        self.assertIn("read in part", areas)

    def test_the_rule_reads_the_realms_setting_and_names_no_folder(self):
        # sd:11194 review: which folders are work is the operator's dashboard.realms row, not a name in the code.
        rules = [{"id": "acme", "label": "Acme", "globs": ["/srv/client/*"]},
                 {"id": "research", "label": "Research", "globs": ["/srv/notes/*"]}]

        def area(*row):
            return metrics_screen._area(*row, {"acme": "work", "work": "personal"})

        self.assertEqual(area("/srv/client/app", "task", None, rules), "work")
        self.assertEqual(area("/srv/notes/one", "task", None, rules), "research")
        self.assertEqual(area("~/repos/research/notes", "task", None, None), "personal",
                         "no realm list: no folder decides")
        self.assertEqual(area("/srv/client/app", "task", None, None), "personal")
        self.assertFalse(hasattr(metrics_screen, "AREA_FOLDERS"))
        self.assertEqual(area(None, "task", None, rules), "personal")
        # sd:16132: an item's own area is work by its type too, never by its id.
        self.assertEqual([area(None, "task", own, rules) for own in ("acme", "work", "gone")], ["work", "personal", "personal"])

    def test_a_failed_read_is_the_parts_error(self):
        from sd_db import reads

        with mock.patch.object(reads, "area_week_rows", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual(self.doc()["areas"], {"error": "OperationalError: database is locked"})

    # Lead review of sd:11194, class: what Areas counts as delivered. Each reader decides it as Today's Delivered
    # table does (`today.delivered`), so a task or followup sd-ship closes, with no shipped_at, counts.
    def closed(self, title, reason, *, area=None, at="2026-09-03T10:00:00Z"):
        """A task moved to done the way `sd-ship`'s close_task moves it, its status note restamped to `at`."""
        made = self.item(title, kind="task", status="in_progress")
        if area:
            self.connection.execute("UPDATE item SET fields = ? WHERE id = ?", (json.dumps({"area": area}), made))
        workflow.change_status(self.connection, made, "done", who="sd-ship", reason=reason)
        self.connection.execute("UPDATE note SET timestamp = ? WHERE item = ? AND kind = 'status_change'"
                                " AND body LIKE '%-> done%'", (at, made))
        self.connection.commit()
        return made

    def test_a_task_sd_ship_closes_counts_as_delivered_with_no_shipped_at(self):
        made = self.closed("Shipped task", f"delivered at {'a' * 40} on origin/main", area="home")
        self.assertIsNone(self.connection.execute("SELECT shipped_at FROM item WHERE id = ?", (made,)).fetchone()[0])
        self.assertEqual(self.doc()["areas"]["weeks"][-1]["areas"]["personal"]["items"], 1)

    def test_a_task_closed_by_hand_is_not_delivered(self):
        self.closed("Closed by hand", "no longer needed", area="home")
        self.assertEqual(self.doc()["areas"]["weeks"][-1]["areas"]["personal"]["items"], 0)

    def test_an_item_with_shipped_at_and_a_delivery_note_counts_once(self):
        made = self.closed("Both", f"delivered at {'b' * 40} on origin/main", area="home")
        self.connection.execute("UPDATE item SET shipped_at = ? WHERE id = ?", ("2026-09-03T10:00:00Z", made))
        self.connection.commit()
        self.assertEqual(self.doc()["areas"]["weeks"][-1]["areas"]["personal"]["items"], 1)


class ThePhases(Fixture):
    """sd:11155: per delivered bundle, the time in each workflow phase, from the rows already stored."""

    e1_reason = GATE

    def stored(self, pending=False):
        from sd_db.writes import create_build

        c = self.connection
        upsert_repo(c, "/repos/phased", remote="https://github.com/example/phased")
        self.lead = self.item("Lead <b>", kind="task", repo="/repos/phased")
        self.member = self.item("Member", kind="task", repo="/repos/phased")
        lead = create_build(c, item=self.lead, role="author", status="done", lane="parallel")
        member = create_build(c, item=self.member, role="author", status="done", lane="parallel", parent=lead)
        c.execute("UPDATE build SET scope = 'build', queued_at = '2026-09-06T08:00:00+00:00' WHERE id IN (?, ?)",
                  (lead, member))
        self.member_build = member
        c.execute("INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, step, "
                  "review_round, created_at, updated_at) VALUES ('aa11', ?, 1, '/repos/phased', 'build/sd-1', 'fixture', "
                  "'/w', '/w', 'enqueued', 1, '2026-09-06T08:02:00+00:00', ?)", (lead, NOW))
        self.lead_build = lead
        # Build: 10 min to the report; review and fix to 09:00, with a failed lane round (4 min of gate) in it.
        self.stamped(self.lead, "2026-09-06T08:12:00+00:00", "Build run aa11 report:\nbuilt")
        self.entry("e1", self.lead, [("2026-09-06T08:20:00+00:00", "pending", None),
                                     ("2026-09-06T08:21:00+00:00", "running", "prepare"),
                                     ("2026-09-06T08:25:00+00:00", "failed", "prepare")], enqueued="2026-09-06T08:20:00Z",
                   reason=self.e1_reason)
        # The merged entry: enqueued 09:00, prepare 09:05 to 09:35, merged 09:36, landed 09:36:30.
        self.entry("e2", self.lead, [("2026-09-06T09:00:00+00:00", "pending", None),
                                     ("2026-09-06T09:05:00+00:00", "running", "prepare"),
                                     ("2026-09-06T09:35:00+00:00", "running", "merge"),
                                     ("2026-09-06T09:36:00+00:00", "merged", "merge")],
                   enqueued="2026-09-06T09:00:00Z", finished="2026-09-06T09:36:00Z", closes=[self.member], pending=pending)
        self.stamped(self.lead, "2026-09-06T09:36:30+00:00",
                     f"Landed: merged at 0123456789ab{', delivery pending' if pending else ''} (head ba9876543210).")
        c.commit()

    def stamped(self, item, at, body):
        self.connection.execute("INSERT INTO note (item, timestamp, kind, body) VALUES (?, ?, 'comment', ?)", (item, at, body))

    def entry(self, entry, item, rows, *, enqueued, finished=None, closes=None, reason=None, pending=False,
              commit="0123456789ab" + "0" * 28, branch="build/sd-1", claim="deliver"):
        for at, status, step, *more in rows:  # a fourth value: the row's other fields, a train's mark
            body = {"id": entry, "item": item, "title": "Lead", "repository": "example/phased", "status": status,
                    "branch": branch, "claim": claim, **(more[0] if more else {}),
                    "step": step, "enqueued_at": enqueued, "closes": closes, "reason": reason,
                    **({"delivery_pending": True} if pending and status == "merged" else {}),
                    **({"merge_commit": commit} if status == "merged" else {}),
                    "started_at": at.replace("+00:00", "Z") if status != "pending" else None,
                    "finished_at": (finished or at.replace("+00:00", "Z")) if status in ("merged", "failed") else None}
            self.connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                                    (f"lane:v1:example/phased:{entry}", at, json.dumps(body)))

    def read(self, window="today"):
        return metrics_screen.phases(self.connection, now=NOW, window=window, zone=datetime.timezone.utc)

    def test_each_phase_runs_between_its_stored_edges_and_a_bundle_counts_once(self):
        self.stored()
        self.stamped(self.member, "2026-09-06T09:36:31+00:00", "Landed: merged at 0123456789ab (head ba9876543210).")
        self.connection.commit()
        found = self.read()
        self.assertEqual((found["error"], len(found["rows"]), found["unbuilt"]), ("", 1, 0))
        row = found["rows"][0]
        self.assertEqual([i["item"] for i in row["items"]], [self.lead, self.member])
        self.assertEqual({k: v / 60 for k, v in row["phases"].items()},
                         {"queue": 2, "build": 10, "review": 48, "wait": 5, "tripped": 0, "prepare": 30, "post": 1.5})
        self.assertEqual((row["gated"] / 60, row["total"] / 60, row["prepares"]), (4, 96.5, 2))
        self.assertNotIn("gate", row)  # the gate's own time is not on record: this is whole lane rounds
        self.assertEqual(row["rounds"], {"runs": 1, "blocking": 1, "clean": 1, "lane": 0})
        self.assertEqual(found["median_total"] / 60, 96.5)
        self.assertAlmostEqual(sum(found["share"].values()), 1)
        self.assertAlmostEqual(found["share"]["review"], 48 / 96.5)

    def train_member(self, *, finished="2026-09-06T09:36:00Z", noted=False):
        """The merged entry as a train member the train's landing reconciled: the lane writes it no Landed note."""
        self.stored()
        self.connection.execute("DELETE FROM note WHERE body LIKE 'Landed: %'")
        self.entry("e2", self.lead, [("2026-09-06T09:36:00+00:00", "merged", "merge")], enqueued="2026-09-06T09:00:00Z",
                   finished=finished, closes=[self.member])
        row = self.connection.execute("SELECT id, body FROM state WHERE key LIKE '%:e2' ORDER BY id DESC").fetchone()
        body = {**json.loads(row["body"]), "train": {"status": "landed", "reconciled": True, "pull": 7,
                                                      "merge_commit": "0123456789ab" + "0" * 28}}
        self.connection.execute("UPDATE state SET body = ? WHERE id = ?", (json.dumps(body), row["id"]))
        if noted:
            self.stamped(self.lead, "2026-09-06T09:36:30+00:00", "Landed: merged at 0123456789ab (head ba9876543210).")
        self.connection.commit()

    def test_a_train_member_with_no_landed_note_is_delivered_at_its_merge(self):
        self.train_member()
        found = self.read()
        self.assertEqual((len(found["rows"]), found["unbuilt"], found["pending"]), (1, 0, 0))
        row = found["rows"][0]
        self.assertEqual(row["landed"], "2026-09-06T09:36:00Z")
        self.assertEqual({k: None if v is None else v / 60 for k, v in row["phases"].items()},
                         {"queue": 2, "build": 10, "review": 48, "wait": 5, "tripped": 0, "prepare": 30, "post": 1})

    def associate_only(self, key="e2"):
        """An earlier pull request of the item, merged with `--associate-only`: it records, and delivers nothing."""
        rows = self.connection.execute("SELECT id, body FROM state WHERE key = ?",
                                       (f"lane:v1:example/phased:{key}",)).fetchall()
        for row in rows:
            self.connection.execute("UPDATE state SET body = ? WHERE id = ?",
                                    (json.dumps({**json.loads(row["body"]), "claim": "associate-only"}), row["id"]))
        self.connection.commit()

    def test_an_associate_only_merge_with_its_landed_note_is_no_delivery(self):
        """Lane review of build/sd-2429: the lane writes the same Landed note for an associate-only merge."""
        self.stored()
        self.associate_only()
        found = self.read()
        self.assertEqual((found["rows"], found["unbuilt"], found["pending"]), ([], 0, 0))

    def test_an_associate_only_train_member_is_no_delivery(self):
        self.train_member()
        self.associate_only()
        found = self.read()
        self.assertEqual((found["rows"], found["unbuilt"], found["pending"]), ([], 0, 0))

    def test_a_merged_entry_with_its_landed_note_counts_once(self):
        self.train_member(noted=True)
        found = self.read()
        self.assertEqual((len(found["rows"]), found["rows"][0]["landed"]), (1, "2026-09-06T09:36:30+00:00"))

    def test_a_train_member_merged_before_the_window_is_not_delivered_in_it(self):
        self.train_member(finished="2026-09-05T23:59:00Z")
        self.assertEqual(self.read()["rows"], [])

    def test_a_train_member_merged_after_now_is_not_delivered_yet(self):
        self.train_member(finished="2099-01-01T00:00:00Z")
        self.assertEqual(self.read()["rows"], [])

    def test_a_missing_edge_is_none_never_invented(self):
        self.stored()
        self.connection.execute("DELETE FROM note WHERE body LIKE 'Build run % report:%'")
        self.connection.execute("UPDATE build SET queued_at = '2026-09-06T08:30:00+00:00'")  # a re-queue after the run
        self.connection.commit()
        row = self.read()["rows"][0]
        self.assertEqual({k: v for k, v in row["phases"].items() if v is None}, {"queue": None, "build": None, "review": None})
        self.assertIsNone(row["gated"])
        self.assertEqual((row["phases"]["prepare"] / 60, row["total"] / 60), (30, 94.5))

    def test_a_landing_pairs_with_its_entry_by_merge_commit_not_by_time(self):
        """An old merged entry of the same item gave a 6,970-minute post-merge in the prototype. Review of
        build/sd-2429: paired by item and time, an earlier delivered merge stood in for a later pending one."""
        self.stored(pending=True)
        self.entry("e0", self.lead, [("2026-09-06T09:10:00+00:00", "running", "prepare"),
                                     ("2026-09-06T09:12:00+00:00", "merged", "merge")],
                   enqueued="2026-09-06T09:09:00Z", commit="a" * 40)
        self.connection.commit()
        found = self.read()
        self.assertEqual((found["rows"], found["pending"]), ([], 1))
        self.connection.execute("UPDATE note SET body = 'Landed: merged at aaaaaaaaaaaa (head ba9876543210).', "
                                "timestamp = '2026-09-06T11:30:00+00:00' WHERE body LIKE 'Landed:%'")
        self.connection.commit()
        row = self.read()["rows"][0]  # its own entry, however far the note: the commit names it
        self.assertEqual((row["phases"]["prepare"], row["phases"]["post"], row["prepares"]), (120, 8280, 3))

    def test_a_pending_landing_with_no_build_run_is_not_a_landed_item(self):
        """Review of build/sd-2429: `unbuilt` counted a pending note as landed."""
        self.stored()
        loose = self.item("Hand built", kind="task", repo="/repos/phased")
        self.stamped(loose, "2026-09-06T10:00:00+00:00", "Landed: merged at fedcba987654, delivery pending (head 0123).")
        self.connection.commit()
        self.assertEqual(self.read()["unbuilt"], 0)

    def dropped(self):
        self.connection.execute("UPDATE build SET status = 'cancelled', result = 'cancelled on its own by operator: "
                                "left out of run aa11' WHERE id = ?", (self.member_build,))
        rows = self.connection.execute("SELECT id, body FROM state WHERE key = 'lane:v1:example/phased:e2'").fetchall()
        for row in rows:
            self.connection.execute("UPDATE state SET body = ? WHERE id = ?",
                                    (json.dumps({**json.loads(row["body"]), "closes": None}), row["id"]))

    def test_a_dropped_members_lane_round_is_not_the_bundles(self):
        """Review of build/sd-2429: a member a subset retry dropped ran its own prepare inside the review window."""
        self.stored()
        self.dropped()
        self.entry("e3", self.member, [("2026-09-06T08:30:00+00:00", "pending", None),
                                       ("2026-09-06T08:31:00+00:00", "running", "prepare"),
                                       ("2026-09-06T08:41:00+00:00", "failed", "prepare")],
                   enqueued="2026-09-06T08:30:00Z", reason=GATE)
        self.connection.commit()
        row = self.read()["rows"][0]
        self.assertEqual((row["gated"] / 60, row["prepares"]), (4, 2))

    def test_a_dropped_members_own_landing_is_not_the_bundles_delivery(self):
        """Review of build/sd-2429: the dropped member landed alone; the bundle it left did not."""
        self.stored()
        self.dropped()
        self.connection.execute("DELETE FROM note WHERE body LIKE 'Landed:%'")
        self.entry("e3", self.member, [("2026-09-06T09:40:00+00:00", "running", "prepare"),
                                       ("2026-09-06T09:50:00+00:00", "merged", "merge")],
                   enqueued="2026-09-06T09:39:00Z", commit="c" * 40)
        self.stamped(self.member, "2026-09-06T09:50:30+00:00", "Landed: merged at cccccccccccc (head ba9876543210).")
        self.connection.commit()
        found = self.read()
        self.assertEqual((found["rows"], found["unbuilt"]), ([], 1))

    def test_a_merge_with_its_delivery_pending_is_not_delivered_until_it_is(self):
        """Review of build/sd-2429: `sd-ship` merged and closed nothing yet; `sd-ship reconcile` clears the flag."""
        self.stored(pending=True)
        found = self.read()
        self.assertEqual(found["rows"], [])
        self.assertEqual(found.get("pending"), 1)
        rows = self.connection.execute("SELECT id, body FROM state WHERE key = 'lane:v1:example/phased:e2'").fetchall()
        for row in rows:
            body = json.loads(row["body"])
            body.pop("delivery_pending", None)
            self.connection.execute("UPDATE state SET body = ? WHERE id = ?", (json.dumps(body), row["id"]))
        self.connection.commit()
        found = self.read()
        self.assertEqual((len(found["rows"]), found["pending"]), (1, 0))

    def test_only_a_lane_round_that_reached_the_gate_is_a_full_gate_round(self):
        """Review of build/sd-2429: a round the review stopped ran no gate; it is a review-only round."""
        self.e1_reason = REVIEW
        self.stored()
        row = self.read()["rows"][0]
        self.assertEqual((row["gated"], row["phases"]["review"] / 60, row["prepares"]), (0, 48, 2))

    def test_an_item_cancelled_out_of_the_bundle_is_not_delivered_with_it(self):
        """Review of build/sd-2429: a subset retry drops a member; the merged entry delivers only the rest."""
        self.stored()
        self.dropped()
        self.connection.commit()
        row = self.read()["rows"][0]
        self.assertEqual([i["item"] for i in row["items"]], [self.lead])
        self.assertEqual(row["phases"]["prepare"], 1800)

    def sibling(self):
        """A later build of the lead item, cancelled after its run built nothing: sd:11135's 2423."""
        from sd_db.writes import create_build

        c = self.connection
        later = create_build(c, item=self.lead, role="author", status="cancelled", lane="parallel")
        c.execute("UPDATE build SET scope = 'build', queued_at = '2026-09-06T09:10:00+00:00', "
                  "result = 'cancelled by operator' WHERE id = ?", (later,))
        c.execute("INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, step, "
                  "review_round, created_at, updated_at, outcome) VALUES ('bb22', ?, 1, '/repos/phased', "
                  "'build/sd-2', 'fixture', '/w', '/w', 'building', 0, '2026-09-06T09:11:00+00:00', ?, 'blocked')",
                  (later, NOW))
        self.stamped(self.lead, "2026-09-06T09:12:00+00:00", "Build run bb22 report:\nbuilt nothing")
        c.commit()

    def test_a_cancelled_sibling_build_is_not_the_delivering_bundle(self):
        """Lane review of build/sd-2429 (reads.py:1812): the newest build queued before the landing was a
        cancelled one that built nothing; the run whose branch the merged entry names delivered it."""
        self.stored()
        self.sibling()
        found = self.read()
        self.assertEqual((len(found["rows"]), found["unbuilt"]), (1, 0))
        row = found["rows"][0]
        self.assertEqual({k: v / 60 for k, v in row["phases"].items()},
                         {"queue": 2, "build": 10, "review": 48, "wait": 5, "tripped": 0, "prepare": 30, "post": 1.5})
        self.assertEqual((row["lead"], row["gated"] / 60, row["prepares"]), (self.lead, 4, 2))

    def test_a_cancelled_siblings_lane_round_is_not_the_bundles(self):
        """Class pass of the lane review: the sibling's own entry failed at the gate inside the review window."""
        self.stored()
        self.sibling()
        self.entry("e4", self.lead, [("2026-09-06T08:40:00+00:00", "pending", None),
                                     ("2026-09-06T08:41:00+00:00", "running", "prepare"),
                                     ("2026-09-06T08:51:00+00:00", "failed", "prepare")],
                   enqueued="2026-09-06T08:40:00Z", reason=GATE, branch="build/sd-2")
        self.connection.commit()
        row = self.read()["rows"][0]
        self.assertEqual((row["gated"] / 60, row["prepares"]), (4, 2))

    def test_a_lane_round_fix_handed_back_keeps_its_full_gate_time(self):
        """Review of build/sd-2429 (metrics_screen.py:760): Fix hands the failed lane entry back to its builder
        (`build._hand_back`), which writes it `cancelled`; Phases read that row and dropped its 4 gate minutes."""
        from sd_db import build

        self.stored()
        row = self.connection.execute("SELECT key, body FROM state WHERE key = 'lane:v1:example/phased:e1' "
                                      "ORDER BY id DESC").fetchone()
        build._hand_back(self.connection, row["key"], json.loads(row["body"]), "aa11", who="operator", by="Fix",
                         stamp="2026-09-06T08:30:00+00:00")
        self.connection.commit()
        found = self.read()["rows"][0]
        self.assertEqual((found["gated"] / 60, found["prepares"]), (4, 2))

    def test_a_gate_slot_timeout_before_a_failed_gate_is_no_full_gate_time(self):
        """Review of build/sd-2429 (metrics_screen.py:771): a claim whose gate slot wait ran out is put back
        pending (`sd_lane.requeue`) and ran no gate; only the later claim that failed the gate is gate work."""
        self.stored()
        self.connection.execute("DELETE FROM state WHERE key = 'lane:v1:example/phased:e1'")
        self.entry("e1", self.lead, [("2026-09-06T08:20:00+00:00", "pending", None),
                                     ("2026-09-06T08:21:00+00:00", "running", "prepare"),
                                     ("2026-09-06T08:31:00+00:00", "pending", "prepare",
                                      {"slot_waits": 1, "slot_wait": {"step": "prepare"}}),
                                     ("2026-09-06T08:32:00+00:00", "running", "prepare"),
                                     ("2026-09-06T08:36:00+00:00", "failed", "prepare")],
                   enqueued="2026-09-06T08:20:00Z", reason=GATE)
        self.connection.commit()
        row = self.read()["rows"][0]
        self.assertEqual((row["gated"] / 60, row["prepares"]), (4, 3))

    def test_a_bundle_shows_its_own_review_rounds_not_the_items_lifetime(self):
        """Review of build/sd-2429 (metrics_screen.py:776, :822): an abandoned earlier build of the lead
        item, with 3 blocking rounds and a lane review on its own branch, is no round of the bundle that
        delivered it; the bundle's lane review on its branch is."""
        from sd_db.writes import create_build

        self.stored()
        c = self.connection
        old = create_build(c, item=self.lead, role="author", status="cancelled", lane="parallel")
        c.execute("UPDATE build SET scope = 'build', result = 'cancelled by operator' WHERE id = ?", (old,))
        c.execute("INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, step, "
                  "review_round, created_at, updated_at) VALUES ('dd44', ?, 1, '/repos/phased', 'build/sd-9', "
                  "'fixture', '/w', '/w', 'enqueued', 3, '2026-09-05T08:00:00+00:00', ?)", (old, NOW))
        for key, branch in (("ship:old", "build/sd-9"), ("ship:new", "build/sd-1")):
            c.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                      (key, NOW, json.dumps({"item": self.lead, "branch": branch, "passes": [{"report": {}}],
                                             "repository": "example/phased", "merge_commit": MERGED})))
        c.commit()
        row = self.read()["rows"][0]
        self.assertEqual(row["rounds"], {"runs": 1, "blocking": 1, "clean": 1, "lane": 1})

    def test_lane_rounds_join_by_repository_branch_and_merge_commit(self):
        """sd:11225: another repository's pull request on the same branch name, or an earlier one of this
        repository that merged at another commit, is no lane round of this bundle."""
        self.stored()
        c = self.connection
        for key, repository, commit in (("ship:here", "example/phased", MERGED),
                                        ("ship:other-repo", "example/other", MERGED),
                                        ("ship:earlier", "example/phased", "f" * 40),
                                        ("ship:unmerged", "example/phased", None)):
            c.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                      (key, NOW, json.dumps({"item": self.lead, "branch": "build/sd-1", "repository": repository,
                                             "merge_commit": commit, "passes": [{"report": {}}, {"report": {}}]})))
        c.commit()
        self.assertEqual(self.read()["rows"][0]["rounds"]["lane"], 2)

    def test_a_landing_from_a_hand_branch_is_unbuilt_whatever_build_sat_queued(self):
        """sd:11135: the lead's own branch landed while cancelled build 2423 sat queued."""
        self.stored()
        self.sibling()
        rows = self.connection.execute("SELECT id, body FROM state WHERE key = 'lane:v1:example/phased:e2'").fetchall()
        for row in rows:
            self.connection.execute("UPDATE state SET body = ? WHERE id = ?",
                                    (json.dumps({**json.loads(row["body"]), "branch": "fix/hand-made"}), row["id"]))
        self.connection.commit()
        found = self.read()
        self.assertEqual((found["rows"], found["unbuilt"]), ([], 1))

    def trained(self, rows):
        self.connection.execute("DELETE FROM state WHERE key = 'lane:v1:example/phased:e2'")
        self.entry("e2", self.lead, rows, enqueued="2026-09-06T09:00:00Z", finished="2026-09-06T09:36:00Z",
                   closes=[self.member])
        self.connection.commit()

    def test_a_tripped_entry_counts_its_trip_apart_from_lane_wait(self):
        """sd:14254: the breaker held the entry 09:01 to its release at 09:03; that is no wait for the lane, so
        lane wait keeps 3 of its 5 minutes and the trip reads 2. An entry never tripped reads 0."""
        trip = {"released_trip": {"round": 6, "tripped_at": "2026-09-06T09:01:00Z", "released_at": "2026-09-06T09:03:00Z"}}
        self.stored()
        self.trained([("2026-09-06T09:00:00+00:00", "pending", None),
                      ("2026-09-06T09:05:00+00:00", "running", "prepare", trip),
                      ("2026-09-06T09:25:00+00:00", "running", "train", trip),
                      ("2026-09-06T09:36:00+00:00", "merged", "train", trip)])
        row = self.read()["rows"][0]
        self.assertEqual({k: row["phases"][k] / 60 for k in ("wait", "tripped", "prepare")},
                         {"wait": 3, "tripped": 2, "prepare": 20})
        self.connection.execute("DELETE FROM state WHERE key = 'lane:v1:example/phased:e2'")
        self.trained([("2026-09-06T09:00:00+00:00", "pending", None), ("2026-09-06T09:05:00+00:00", "running", "prepare"),
                      ("2026-09-06T09:25:00+00:00", "running", "train"), ("2026-09-06T09:36:00+00:00", "merged", "train")])
        self.assertEqual(self.read()["rows"][0]["phases"]["tripped"], 0)

    def test_a_train_lead_prepares_to_its_train_and_posts_from_it(self):
        """sd:11164: the lead merged at `step: train`, which its train landed. Its prepare ends at that row,
        and post-merge runs from it to the Landed note at 09:36:30; v1 showed `-` for both."""
        found = self.lane_phases([("2026-09-06T09:00:00+00:00", "pending", None),
                                  ("2026-09-06T09:05:00+00:00", "running", "prepare"),
                                  ("2026-09-06T09:25:00+00:00", "running", "train"),
                                  ("2026-09-06T09:36:00+00:00", "merged", "train")])
        self.assertEqual(found, ({"wait": 5, "prepare": 20, "post": 11.5}, 2))

    def test_a_train_member_prepares_while_the_train_prepared_it(self):
        """sd:11164: the train prepared the pending member from 09:05 (`train_preparing`) to 09:30, when its
        row followed the prepared head. The claim that only read the landed train back prepared nothing."""
        found = self.lane_phases([("2026-09-06T09:00:00+00:00", "pending", None),
                                  ("2026-09-06T09:05:00+00:00", "pending", None, {"train_preparing": "ba98"}),
                                  ("2026-09-06T09:30:00+00:00", "pending", None, self.LANDED),
                                  ("2026-09-06T09:35:00+00:00", "running", "prepare", self.LANDED),
                                  ("2026-09-06T09:36:00+00:00", "merged", "merge", self.LANDED)])
        self.assertEqual(found, ({"wait": 5, "prepare": 25, "post": 6.5}, 2))

    def test_a_member_that_dropped_out_of_a_train_prepares_then_and_on_its_own_claim(self):
        """sd:11164: the train prepared the member 09:05 to 09:10, then it could not follow (`train_placed`)
        and merged alone on its own claim. Both are lane prepares; the wait between is lane wait."""
        found = self.lane_phases([("2026-09-06T09:00:00+00:00", "pending", None),
                                  ("2026-09-06T09:05:00+00:00", "pending", None, {"train_preparing": "ba98"}),
                                  ("2026-09-06T09:10:00+00:00", "pending", None,
                                   {"train_preparing": "ba98", "train_placed": "dc76"}),
                                  ("2026-09-06T09:20:00+00:00", "running", "prepare"),
                                  ("2026-09-06T09:34:00+00:00", "running", "merge"),
                                  ("2026-09-06T09:36:00+00:00", "merged", "merge")])
        self.assertEqual(found, ({"wait": 15, "prepare": 19, "post": 2.5}, 3))

    def test_a_put_back_train_lead_reconciled_on_its_next_claim_prepares_to_its_train(self):
        """sd:11164: the train landed, then the claim was put back before it finished; the next claim only
        read the landing back (no `step: merge` of its own), so it prepared nothing, and post-merge runs from
        the train."""
        found = self.lane_phases([("2026-09-06T09:00:00+00:00", "pending", None),
                                  ("2026-09-06T09:05:00+00:00", "running", "prepare"),
                                  ("2026-09-06T09:15:00+00:00", "running", "train"),
                                  ("2026-09-06T09:20:00+00:00", "pending", "train"),
                                  ("2026-09-06T09:25:00+00:00", "running", "prepare"),
                                  ("2026-09-06T09:36:00+00:00", "merged", "merge")])
        self.assertEqual(found, ({"wait": 5, "prepare": 10, "post": 21.5}, 2))

    UNRECONCILED = {"train": {"status": "landed", "reconciled": False, "pull": 7}}

    def test_a_member_whose_claim_reconciled_its_landed_train_prepared_only_in_the_train(self):
        """Review of build/sd-2441: the train landed the member and its reconcile at the landing was refused;
        the member's next claim's prepare answered merged (`reconciled`) and wrote `step: merge`. That claim
        read the landing back: it is no second prepare."""
        found = self.lane_phases([("2026-09-06T09:00:00+00:00", "pending", None),
                                  ("2026-09-06T09:05:00+00:00", "pending", None, {"train_preparing": "ba98"}),
                                  ("2026-09-06T09:30:00+00:00", "pending", None, self.UNRECONCILED),
                                  ("2026-09-06T09:33:00+00:00", "running", "prepare", self.UNRECONCILED),
                                  ("2026-09-06T09:35:00+00:00", "running", "merge", self.UNRECONCILED),
                                  ("2026-09-06T09:36:00+00:00", "merged", "merge",
                                   {**self.UNRECONCILED, "reconciled": True})])
        self.assertEqual(found, ({"wait": 5, "prepare": 25, "post": 6.5}, 2))

    def test_a_put_back_lead_whose_next_prepare_reconciled_its_train_prepares_to_the_train(self):
        """Review of build/sd-2441: as the read-back claim above, for a lead put back after its train landed;
        its first prepare ends at its `step: train` row."""
        found = self.lane_phases([("2026-09-06T09:00:00+00:00", "pending", None),
                                  ("2026-09-06T09:05:00+00:00", "running", "prepare"),
                                  ("2026-09-06T09:15:00+00:00", "running", "train"),
                                  ("2026-09-06T09:20:00+00:00", "pending", None),
                                  ("2026-09-06T09:25:00+00:00", "running", "prepare"),
                                  ("2026-09-06T09:30:00+00:00", "running", "merge"),
                                  ("2026-09-06T09:36:00+00:00", "merged", "merge", {"reconciled": True})])
        self.assertEqual(found, ({"wait": 5, "prepare": 10, "post": 21.5}, 2))

    def test_a_solo_pr_keeps_its_prepare_and_post_merge(self):
        self.stored()
        row = self.read()["rows"][0]
        self.assertEqual((row["phases"]["prepare"] / 60, row["phases"]["post"] / 60), (30, 1.5))

    def test_a_train_that_did_not_settle_prepares_again_on_its_next_claim(self):
        """A train merge not read back fails `step: train`, retryable; the next claim's prepare counts too."""
        self.stored()
        self.trained([("2026-09-06T09:00:00+00:00", "pending", None),
                      ("2026-09-06T09:05:00+00:00", "running", "prepare"),
                      ("2026-09-06T09:15:00+00:00", "running", "train"),
                      ("2026-09-06T09:20:00+00:00", "failed", "train"),
                      ("2026-09-06T09:21:00+00:00", "pending", None),
                      ("2026-09-06T09:30:00+00:00", "running", "prepare"),
                      ("2026-09-06T09:34:00+00:00", "running", "merge"),
                      ("2026-09-06T09:36:00+00:00", "merged", "merge")])
        row = self.read()["rows"][0]  # the unread train is prepare up to its failure: nothing was known to merge
        self.assertEqual((row["phases"]["prepare"] / 60, row["phases"]["post"] / 60, row["prepares"]), (19, 2.5, 3))

    def test_a_wait_for_a_second_claim_is_lane_wait(self):
        """Review of build/sd-2429 (metrics_screen.py:736): back at pending after a failed train, the entry
        waited 10 minutes for its next claim, and no phase held them."""
        self.stored()
        self.trained([("2026-09-06T09:00:00+00:00", "pending", None),
                      ("2026-09-06T09:05:00+00:00", "running", "prepare"),
                      ("2026-09-06T09:15:00+00:00", "running", "train"),
                      ("2026-09-06T09:20:00+00:00", "failed", "train"),
                      ("2026-09-06T09:21:00+00:00", "pending", None),
                      ("2026-09-06T09:30:00+00:00", "running", "prepare"),
                      ("2026-09-06T09:34:00+00:00", "running", "merge"),
                      ("2026-09-06T09:36:00+00:00", "merged", "merge")])
        row = self.read()["rows"][0]
        self.assertEqual({k: row["phases"][k] / 60 for k in ("wait", "prepare", "post")},
                         {"wait": 15, "prepare": 19, "post": 2.5})

    LANDED = {"train": {"status": "landed", "reconciled": True, "pull": 7, "merge_commit": "0123456789ab" + "0" * 28}}

    def lane_phases(self, rows):
        self.stored()
        self.trained(rows)
        row = self.read()["rows"][0]
        return {k: row["phases"][k] / 60 for k in ("wait", "prepare", "post")}, row["prepares"]

    def test_a_claim_that_found_no_checkout_is_no_prepare(self):
        """Class pass of build/sd-2429: a claim the lane ended before prepare started, skipped, failed at
        `step: worktree`, or put back on a checkout fault, ran no prepare; the next claim's is the first."""
        fault = {"checkout_fault": {"at": "2026-09-06T09:03:00Z", "reason": "origin did not answer"}}
        self.stored()
        for name, ended, carried in [("skipped", ("2026-09-06T09:03:00+00:00", "skipped", "prepare"), {}),
                                     ("worktree", ("2026-09-06T09:03:00+00:00", "failed", "worktree"), {}),
                                     ("fault", ("2026-09-06T09:03:00+00:00", "pending", None, fault), fault)]:
            with self.subTest(name):
                self.connection.execute("DELETE FROM state WHERE key = 'lane:v1:example/phased:e2'")
                self.entry("e2", self.lead, [("2026-09-06T09:00:00+00:00", "pending", None),
                                             ("2026-09-06T09:02:00+00:00", "running", "prepare"),
                                             ended,
                                             ("2026-09-06T09:04:00+00:00", "pending", None, carried),
                                             ("2026-09-06T09:05:00+00:00", "running", "prepare", carried),
                                             ("2026-09-06T09:35:00+00:00", "running", "merge", carried),
                                             ("2026-09-06T09:36:00+00:00", "merged", "merge", carried)],
                           enqueued="2026-09-06T09:00:00Z", finished="2026-09-06T09:36:00Z", closes=[self.member])
                self.connection.commit()
                row = self.read()["rows"][0]
                self.assertEqual(({k: row["phases"][k] / 60 for k in ("wait", "prepare", "post")}, row["prepares"]),
                                 ({"wait": 5, "prepare": 30, "post": 1.5}, 2))

    def test_a_put_back_that_carries_an_old_checkout_fault_still_prepared(self):
        """The fault stays on the row: only the put-back that wrote it ended a claim before its prepare."""
        fault = {"checkout_fault": {"at": "2026-09-06T08:59:00Z", "reason": "origin did not answer"}}
        found = self.lane_phases([("2026-09-06T09:00:00+00:00", "pending", None, fault),
                                  ("2026-09-06T09:05:00+00:00", "running", "prepare", fault),
                                  ("2026-09-06T09:15:00+00:00", "pending", None, fault),
                                  ("2026-09-06T09:20:00+00:00", "running", "prepare", fault),
                                  ("2026-09-06T09:34:00+00:00", "running", "merge", fault),
                                  ("2026-09-06T09:36:00+00:00", "merged", "merge", fault)])
        self.assertEqual(found, ({"wait": 10, "prepare": 24, "post": 2.5}, 3))

    def test_a_lane_round_that_found_no_checkout_is_no_prepare_of_the_bundle(self):
        self.stored()
        self.connection.execute("DELETE FROM state WHERE key = 'lane:v1:example/phased:e1'")
        self.entry("e1", self.lead, [("2026-09-06T08:20:00+00:00", "pending", None),
                                     ("2026-09-06T08:21:00+00:00", "running", "prepare"),
                                     ("2026-09-06T08:22:00+00:00", "skipped", "prepare")],
                   enqueued="2026-09-06T08:20:00Z", reason="the worktree's HEAD moved from the queued head")
        self.connection.commit()
        row = self.read()["rows"][0]
        self.assertEqual((row["gated"], row["prepares"]), (0, 1))

    def test_a_refused_train_is_prepare_up_to_the_lone_merge(self):
        """Review of build/sd-2429 (sd_lane.py:2134): the train did not land, so the entry merged alone; the
        span stopped at the train and the train's time read as post-merge."""
        self.stored()
        self.trained([("2026-09-06T09:00:00+00:00", "pending", None),
                      ("2026-09-06T09:05:00+00:00", "running", "prepare"),
                      ("2026-09-06T09:15:00+00:00", "running", "train"),
                      ("2026-09-06T09:30:00+00:00", "running", "merge"),
                      ("2026-09-06T09:36:00+00:00", "merged", "merge")])
        row = self.read()["rows"][0]
        self.assertEqual({k: row["phases"][k] / 60 for k in ("wait", "prepare", "post")},
                         {"wait": 5, "prepare": 25, "post": 6.5})

    def test_a_lane_rounds_refused_train_counts_whole_in_its_gate_round(self):
        """Review of build/sd-2429 (metrics_screen.py:660): an earlier round's refused train is its prepare."""
        self.stored()
        self.connection.execute("DELETE FROM state WHERE key = 'lane:v1:example/phased:e1'")
        self.entry("e1", self.lead, [("2026-09-06T08:20:00+00:00", "pending", None),
                                     ("2026-09-06T08:21:00+00:00", "running", "prepare"),
                                     ("2026-09-06T08:23:00+00:00", "running", "train"),
                                     ("2026-09-06T08:25:00+00:00", "failed", "train")],
                   enqueued="2026-09-06T08:20:00Z", reason=GATE)
        self.connection.commit()
        self.assertEqual(self.read()["rows"][0]["gated"] / 60, 4)

    def rebuilt(self, *, noted, was=""):
        """The lead sends the bundle back to its builder at 08:40 (or a loss retry resumes it at aa11's 08:30
        release, with no note); run cc33 starts 08:45 and reports 08:55."""
        c, lead = self.connection, self.lead_build
        c.execute("UPDATE runner_run SET released_at = '2026-09-06T08:30:00+00:00' WHERE id = 'aa11'")
        self.stamped(self.lead, "2026-09-06T07:59:00+00:00", f"Build {was}{lead} queued by operator")
        self.stamped(self.lead, "2026-09-06T08:00:00+00:00", f"Build {was}{lead}0 queued by operator")
        if noted:
            self.stamped(self.lead, "2026-09-06T08:40:00+00:00",
                         f"Build {was}{lead} queued again by operator: Send to builder")
        c.execute("UPDATE build SET queued_at = ? WHERE id = ?",
                  ("2026-09-06T08:40:00+00:00" if noted else "2026-09-06T08:30:00+00:00", lead))
        c.execute("INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, step, "
                  "review_round, created_at, updated_at, released_at) VALUES ('cc33', ?, 2, '/repos/phased', "
                  "'build/sd-1', 'fixture', '/w', '/w', 'enqueued', 0, '2026-09-06T08:45:00+00:00', ?, "
                  "'2026-09-06T08:56:00+00:00')", (lead, NOW))
        self.stamped(self.lead, "2026-09-06T08:55:00+00:00", "Build run cc33 report:\nfixed")
        c.commit()

    def test_a_bundle_sent_back_to_its_builder_queues_and_builds_again_outside_review(self):
        """Review of build/sd-2429 (metrics_screen.py:626, 638, 657): the requeue moved `queued_at` past the first
        run, so queue read none, and the second run's queue and build read as review and fix."""
        self.stored()
        self.rebuilt(noted=True)
        row = self.read()["rows"][0]
        self.assertEqual({k: v / 60 for k, v in row["phases"].items()},
                         {"queue": 3 + 5, "build": 10 + 10, "review": 28 + 5, "wait": 5, "tripped": 0, "prepare": 30, "post": 1.5})
        self.assertEqual((row["gated"] / 60, row["total"] / 60), (4, 97.5))

    def test_queue_notes_written_before_051_read_as_queue_notes(self):
        """Pack sd:11274: migration 054 leaves notes as written, so a queue note keeps its old wording."""
        self.stored()
        self.rebuilt(noted=True, was="assign" "ment ")
        row = self.read()["rows"][0]
        self.assertEqual({k: v / 60 for k, v in row["phases"].items()},
                         {"queue": 3 + 5, "build": 10 + 10, "review": 28 + 5, "wait": 5, "tripped": 0, "prepare": 30, "post": 1.5})

    def test_a_resumed_run_with_no_queue_note_waits_from_the_last_runs_release(self):
        self.stored()
        self.rebuilt(noted=False)
        row = self.read()["rows"][0]
        self.assertEqual({k: row["phases"][k] / 60 for k in ("queue", "build", "review")},
                         {"queue": 3 + 15, "build": 10 + 10, "review": 18 + 5})

    def retried(self, start, *, report=None):
        """A Retry at 08:50 starts run dd44 at 08:52 at step `start`, past the build; it enqueues the merged entry at
        09:00 and is released at 09:01, after that enqueue."""
        c, lead = self.connection, self.lead_build
        c.execute("UPDATE runner_run SET released_at = '2026-09-06T08:30:00+00:00' WHERE id = 'aa11'")
        self.stamped(self.lead, "2026-09-06T07:59:00+00:00", f"Build {lead} queued by operator")
        self.stamped(self.lead, "2026-09-06T08:50:00+00:00", f"Build {lead} queued again by operator: Retry")
        c.execute("UPDATE build SET queued_at = '2026-09-06T08:50:00+00:00' WHERE id = ?", (lead,))
        c.execute("INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, step, "
                  "start_step, review_round, created_at, updated_at, released_at) VALUES ('dd44', ?, 2, "
                  "'/repos/phased', 'build/sd-1', 'fixture', '/w', '/w', 'enqueued', ?, 0, "
                  "'2026-09-06T08:52:00+00:00', ?, '2026-09-06T09:01:00+00:00')", (lead, start, NOW))
        if report:
            self.stamped(self.lead, report, "Build run dd44 report:\nfixed")
        c.commit()
        row = self.read()["rows"][0]
        return {k: row["phases"][k] / 60 if row["phases"][k] is not None else None for k in ("queue", "build", "review")}

    def test_a_retry_that_resumes_past_the_build_is_review_not_build(self):
        """Review of build/sd-2429 (metrics_screen.py:630, 688, 690): a run that starts at enqueue runs no builder
        and is released after the enqueue, so its enqueue work read as build and review read none. Class: a run's
        time read as build whatever step it started at; each step a run can start at is tried."""
        for start, report in (("enqueuing", None), ("checking", None), ("cleaning", None), ("reviewing", None),
                              ("reviewing", "2026-09-06T08:55:00+00:00"), ("fixing", "2026-09-06T08:55:00+00:00")):
            with self.subTest(start=start, report=report):
                self.connection.execute("DELETE FROM runner_run")
                self.connection.execute("DELETE FROM note")
                self.connection.execute("DELETE FROM state")
                self.connection.execute("DELETE FROM build")
                self.connection.commit()
                self.stored()
                self.assertEqual(self.retried(start, report=report), {"queue": 3 + 2, "build": 10, "review": 38 + 8})

    def test_a_run_started_after_the_merged_enqueue_is_no_phase_before_it(self):
        """Class pass: a run that checks the lane's result starts after the enqueue; its queue is not review."""
        self.stored()
        c, lead = self.connection, self.lead_build
        self.stamped(self.lead, "2026-09-06T09:08:00+00:00", f"Build {lead} queued again: lane result")
        c.execute("INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, step, "
                  "start_step, review_round, created_at, updated_at, released_at) VALUES ('ee55', ?, 2, "
                  "'/repos/phased', 'build/sd-1', 'fixture', '/w', '/w', 'checking', 'checking', 0, "
                  "'2026-09-06T09:10:00+00:00', ?, '2026-09-06T09:12:00+00:00')", (lead, NOW))
        c.commit()
        row = self.read()["rows"][0]
        self.assertEqual({k: row["phases"][k] / 60 for k in ("queue", "build", "review")},
                         {"queue": 2, "build": 10, "review": 48})

    def test_a_retry_that_builds_again_still_builds(self):
        self.stored()
        for start in ("claimed", "worktree", "building"):
            with self.subTest(start=start):
                self.connection.execute("DELETE FROM runner_run WHERE id = 'dd44'")
                self.connection.execute("DELETE FROM note WHERE body LIKE 'Build run dd44%' OR body LIKE 'Build assi%'")
                self.assertEqual(self.retried(start, report="2026-09-06T08:55:00+00:00"),
                                 {"queue": 3 + 2, "build": 10 + 3, "review": 38 + 5})

    def test_a_lane_body_of_another_shape_is_skipped_not_fatal(self):
        self.stored()
        self.connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', "
                                "'lane:v1:example/phased:bad', ?, ?)", (NOW, json.dumps({"id": "bad", "closes": 5})))
        self.connection.commit()
        self.assertEqual(self.read()["rows"][0]["phases"]["prepare"], 1800)

    def test_the_window_starts_at_local_midnight_and_an_unbuilt_landing_is_counted_apart(self):
        self.stored()
        loose = self.item("Hand built", kind="task", repo="/repos/phased")
        self.stamped(loose, "2026-09-06T10:00:00+00:00", "Landed: merged at fedcba987654 (head 0123456789ab).")
        self.connection.commit()
        later = metrics_screen.phases(self.connection, now=NOW, zone=datetime.timezone(datetime.timedelta(hours=-10)))
        self.assertEqual((later["since"], len(later["rows"]), later["unbuilt"]), ("2026-09-06T10:00:00Z", 0, 1))
        self.assertEqual(len(self.read("7d")["rows"]), 1)
        with self.assertRaises(ValueError):
            metrics_screen.phases(self.connection, now=NOW, window="1y")

    def test_the_document_carries_the_phases_and_a_failed_read_is_its_error(self):
        self.stored()
        self.assertEqual(len(metrics_screen.document(self.connection, now=NOW, window="7d")["phases"]["rows"]), 1)
        with mock.patch.object(reads, "lane_passes_by_merge", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual(self.doc()["phases"], {"error": "OperationalError: database is locked"})


class ThePhaseLook(unittest.TestCase):
    """sd:15135: every phase `metrics_screen.PHASES` names has a fill, a legend swatch and a table column; the
    tripped phase had none, so its rect drew in the SVG default, black."""

    CSS = (PLUGIN / "static" / "metrics.css").read_text(encoding="utf-8")
    HTML = (PLUGIN / "metrics.html").read_text(encoding="utf-8")

    def test_each_phase_has_a_token_fill_and_a_legend_swatch(self):
        for phase in (*metrics_screen.PHASES, "gated"):
            with self.subTest(phase=phase):
                self.assertTrue(re.search(rf"(?<![-\w])\.ph-{phase}\s*\{{[^}}]*fill:\s*var\(--", self.CSS))
                self.assertTrue(re.search(rf"\.ph-legend i\.ph-{phase}\s*\{{[^}}]*background:\s*var\(--", self.CSS))

    def test_the_table_has_a_column_and_a_cell_per_phase(self):
        head = re.search(r'id="ph-table".*?</thead>', self.HTML, re.S)
        assert head is not None
        self.assertIn(">Breaker hold</th>", head.group(0))
        for phase in metrics_screen.PHASES:
            with self.subTest(phase=phase):
                self.assertIn(f"cell(M.{phase}", METRICS_JS)
                self.assertIn(f"cell(r.phases.{phase}", METRICS_JS)


class TheWaste(Fixture):
    """sd:12594: the waste view, each reading from fixture rows with a known answer. NOW is 2026-09-06T12:00Z, so
    the 30 days start 2026-08-07T12:00Z."""

    IN, OUT = "2026-09-05T10:00:00+00:00", "2026-08-01T10:00:00+00:00"

    def ran(self, title, status, runs, *, ended=IN, parent=None, result=None, run_count=None, scope="build",
            item=None, open_runs=()):
        """An item, or `item`, and a `scope` row for it with `status`, ended at `ended`. `runs` holds one tuple
        per run: the dollars of each of its cost rows, None for a row with no figure; an empty tuple is a run
        with no row. A run is released unless `open_runs` names its number."""
        c = self.connection
        item = self.item(title, kind="task") if item is None else item
        build = self.build(item, status=status, parent=parent)
        c.execute("UPDATE build SET scope = ?, ended = ?, result = ?, run_count = ? WHERE id = ?",
                  (scope, ended, result, run_count if run_count is not None else len(runs), build))
        for n, rows in enumerate(runs, 1):
            c.execute("INSERT INTO runner_run (id, build, run, branch, owner, work_path, retained_path, created_at, "
                      "updated_at, released_at) VALUES (?, ?, ?, 'build/sd-1', 'fixture', '/wt', '/wt', ?, ?, ?)",
                      (f"run-{build}-{n}", build, n, self.IN, self.IN, None if n in open_runs else self.IN))
            for usd in rows:
                self.cost("run", self.IN, role="author", build=build, pass_=f"run-{build}-{n}", usd=usd)
        c.commit()
        return item, build

    def cancel(self, item, at=IN):
        from sd_db.progress import cancel_work, task_guard

        cancel_work(self.connection, item, reason="nobody will do it", who="operator", guard=task_guard)
        fields = json.loads(self.connection.execute("SELECT fields FROM item WHERE id = ?", (item,)).fetchone()[0])
        fields["completion"]["at"] = at
        self.connection.execute("UPDATE item SET fields = ? WHERE id = ?", (json.dumps(fields), item))
        self.connection.commit()

    def entry(self, key, at, status="failed", *, repository="example/alpha", branch="build/sd-1", **more):
        body = {"id": key, "item": 1, "repository": repository, "branch": branch, "status": status,
                "claim": "deliver", "enqueued_at": at, **more}
        self.connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                                (f"lane:v1:{repository}:{key}", NOW, json.dumps(body)))
        self.connection.commit()

    def waste(self):
        return waste_screen.waste(self.connection, now=NOW)

    def test_cancelled_builds_sum_their_runs_and_a_run_with_no_cost_is_unknown(self):
        self.ran("Cancelled after two runs", "cancelled", [(2.0, 1.5), ()])
        self.ran("Cancelled, its row holds no figure", "cancelled", [(None,)])
        self.ran("Cancelled before the window", "cancelled", [(9.0,)], ended=self.OUT)
        self.ran("Cancelled before it ran", "cancelled", [])
        self.ran("Delivered", "done", [(7.0,)])
        found = self.waste()
        self.assertEqual((found["error"], found["days"]), ("", 30))
        self.assertEqual(found["builds"], {"count": 2, "runs": 3, "unknown": 2, "usd": 3.5})
        self.assertEqual(self.doc()["waste"]["builds"], found["builds"])

    def test_a_cancelled_build_whose_end_is_no_time_is_in_no_window(self):
        """A stamp is parsed, never compared as text: text that is no time sorts after every date, and would
        read as cancelled in the window."""
        for ended in (None, "", "garbage", "zz", '["2026-09-05"]', "2026-09-05T10:00:00+00:00 or so"):
            self.ran("Cancelled, its end does not read", "cancelled", [(4.0,)], ended=ended)
        self.assertEqual(self.waste()["builds"], {"count": 0, "runs": 0, "unknown": 0, "usd": 0.0})
        # An end in another zone is the same moment: 2026-08-07T14:30+02:00 is half an hour into the window.
        self.ran("Cancelled, its end in another zone", "cancelled", [(2.0,)], ended="2026-08-07T14:30:00+02:00")
        self.ran("Cancelled before the window, in another zone", "cancelled", [(9.0,)], ended="2026-08-07T12:30:00+02:00")
        self.assertEqual(self.waste()["builds"], {"count": 1, "runs": 1, "unknown": 0, "usd": 2.0})

    def test_runs_that_all_lack_a_cost_read_unknown_and_no_run_reads_zero(self):
        """The check's last clause: a run with no recorded cost counts as unknown, never as 0."""
        self.assertEqual(self.waste()["builds"], {"count": 0, "runs": 0, "unknown": 0, "usd": 0.0})
        self.ran("Cancelled, no cost row", "cancelled", [()])
        self.ran("Cancelled, no figure", "cancelled", [(None, None)])
        self.assertEqual(self.waste()["builds"], {"count": 2, "runs": 2, "unknown": 2, "usd": None})
        self.assertEqual(self.waste()["total"], {"runs": 2, "unknown": 2, "usd": None})

    def test_an_item_cancelled_after_spend_counts_its_runs_and_one_never_built_counts_nothing(self):
        spent, _ = self.ran("Built, then cancelled", "blocked", [(4.0,), ()])
        self.cancel(spent)
        self.cancel(self.item("Cancelled, never built", kind="task"))
        self.cancel(self.ran("Cancelled before the window", "blocked", [(9.0,)])[0], at=self.OUT)
        self.ran("Built and still open", "blocked", [(7.0,)])
        self.assertEqual(self.waste()["items"], {"count": 1, "runs": 2, "unknown": 1, "usd": 4.0})

    def test_an_item_whose_fields_or_receipt_do_not_read_is_no_cancelled_item(self):
        """An item's fields are stored text: fields that are no JSON, or a completion of another shape, are no
        receipt of a cancel, so the item is no row and the read does not fail."""
        at = '"at": "2026-09-05T10:00:00+00:00"'
        for fields in (None, "", "not json", "[]", "null", "3", '{"completion": "cancelled"}', '{"completion": []}',
                       '{"completion": {"outcome": "cancelled"}}', '{"completion": {"outcome": "cancelled", "at": null}}',
                       '{"completion": {"outcome": "cancelled", "at": 20260905}}',
                       '{"completion": {"outcome": "cancelled", "at": ["2026-09-05"]}}',
                       '{"completion": {"outcome": ["cancelled"], %s}}' % at, '{"completion": {"outcome": "Cancelled ", %s}}' % at,
                       '{"completion": {"outcome": "done", %s}}' % at, '{"completion": {"outcome": null, %s}}' % at):
            item, _ = self.ran("Built, fields of another shape", "blocked", [(4.0,)])
            self.connection.execute("UPDATE item SET status = 'done', fields = ? WHERE id = ?", (fields, item))
        self.connection.commit()
        self.assertEqual(self.waste()["items"], {"count": 0, "runs": 0, "unknown": 0, "usd": 0.0})
        # The same rows with a receipt that reads: every one is a row, so the shapes above were the difference.
        self.connection.execute("UPDATE item SET fields = ? WHERE status = 'done'",
                                ('{"completion": {"outcome": "cancelled", %s}}' % at,))
        self.connection.commit()
        self.assertEqual(self.waste()["items"], {"count": 16, "runs": 16, "unknown": 0, "usd": 64.0})

    def test_a_cancelled_bundle_member_counts_the_runs_it_was_in(self):
        """A bundle's runs hang on its lead. A member counts them as Review rounds per item does: all of them,
        or, cancelled on its own, those up to the last run it was in."""
        from sd_db.runner import ALONE

        _, lead = self.ran("Lead", "blocked", [(1.0,), (2.0,)])
        member, _ = self.ran("Member to the end", "blocked", [], parent=lead)
        early, _ = self.ran("Member that left after run 1", "cancelled", [], parent=lead,
                            result=f"{ALONE}operator", run_count=1)
        self.cancel(early)
        self.assertEqual(self.waste()["items"], {"count": 1, "runs": 1, "unknown": 0, "usd": 1.0})
        self.cancel(member)
        # Run 1 was both members' run: its dollars count once.
        self.assertEqual(self.waste()["items"], {"count": 2, "runs": 2, "unknown": 0, "usd": 3.0})
        self.assertEqual(self.waste()["total"], {"runs": 2, "unknown": 0, "usd": 3.0})

    NONE = {"count": 0, "runs": 0, "unknown": 0, "usd": 0.0}

    def test_a_cancelled_row_of_another_scope_is_no_cancelled_build(self):
        """The build table holds a design draft's, a teammate's and a runner's rows too, each by its `scope`. A
        cancelled row of another scope is no cancelled build, and its runs are no build run of a cancelled item."""
        scopes = ("draft", "teammate", "item", "", "BUILD", "build ", "rebuild")
        for scope in scopes:
            item, _ = self.ran("Cancelled, of another scope", "cancelled", [(4.0,)], scope=scope)
            self.cancel(item)
        found = self.waste()
        self.assertEqual((found["builds"], found["items"]), (self.NONE, self.NONE))
        self.assertEqual(found["total"], {"runs": 0, "unknown": 0, "usd": 0.0})
        # The same rows as builds: each one counts, so the scope was the difference.
        self.connection.execute("UPDATE build SET scope = 'build'")
        self.connection.commit()
        every = {"count": len(scopes), "runs": len(scopes), "unknown": 0, "usd": 4.0 * len(scopes)}
        found = self.waste()
        self.assertEqual((found["builds"], found["items"]), (every, every))

    def test_a_cancelled_item_counts_the_runs_of_its_builds_and_of_no_other_row(self):
        item, _ = self.ran("Designed, built, then cancelled", "blocked", [(4.0,)])
        self.ran(None, "done", [(9.0,)], scope="draft", item=item)
        self.ran(None, "cancelled", [(7.0,)], scope="teammate", item=item)
        self.cancel(item)
        self.assertEqual(self.waste()["items"], {"count": 1, "runs": 1, "unknown": 0, "usd": 4.0})
        # A build row under a row of another scope: the runs hang on that row, and they are no build runs.
        _, draft = self.ran("A draft with a run", "done", [(9.0,)], scope="draft")
        under, _ = self.ran("A build row under the draft", "blocked", [], parent=draft)
        self.cancel(under)
        self.assertEqual(self.waste()["items"], {"count": 1, "runs": 1, "unknown": 0, "usd": 4.0})

    def test_a_member_cancelled_on_its_own_counts_no_run_that_is_still_open(self):
        """As Review rounds per item reads a bundle (`reads.review_costs`): a member cancelled on its own is in
        the released runs up to its `run_count`. The run still open counts once it is released."""
        from sd_db.runner import ALONE

        _, lead = self.ran("Lead, its second run open", "running", [(1.0,), (2.0,)], open_runs=(2,))
        left, _ = self.ran("Member that left in run 2", "cancelled", [], parent=lead, result=f"{ALONE}operator",
                           run_count=2)
        self.cancel(left)
        self.assertEqual(self.waste()["items"], {"count": 1, "runs": 1, "unknown": 0, "usd": 1.0})
        self.connection.execute("UPDATE runner_run SET released_at = ? WHERE released_at IS NULL", (self.IN,))
        self.connection.commit()
        self.assertEqual(self.waste()["items"], {"count": 1, "runs": 2, "unknown": 0, "usd": 3.0})

    def test_the_total_counts_a_run_once_when_its_build_and_its_item_were_both_cancelled(self):
        item, _ = self.ran("Cancelled build of a cancelled item", "cancelled", [(4.0,)])
        self.cancel(item)
        found = self.waste()
        self.assertEqual((found["builds"]["usd"], found["items"]["usd"]), (4.0, 4.0))
        self.assertEqual(found["total"], {"runs": 1, "unknown": 0, "usd": 4.0})

    def test_a_skipped_lead_whose_bundle_delivered_a_member_is_no_cancelled_build(self):
        """Lane review of build/sd-4306: the enqueue cancels a skipped lead (`SKIPPED_ALONE`) and marks the
        delivered member done. The bundle's runs hang on the lead, so the lead's `cancelled` read as the run's
        end charged a delivering run as waste, by member order alone. A build that delivered a member wasted
        none of its runs; one whose members all ended cancelled did."""
        from sd_db.build import SKIPPED_ALONE

        _, lead = self.ran("Lead the run skipped", "cancelled", [(4.0,)], result=f"{SKIPPED_ALONE}run-x: ")
        self.ran("Member the run delivered", "done", [], parent=lead)
        self.assertEqual(self.waste()["builds"], self.NONE)
        # A whole cancel after a member was delivered leaves that member done: the build delivered it.
        _, whole = self.ran("Lead cancelled with its bundle", "cancelled", [(2.0,)])
        self.ran("Member delivered before the cancel", "done", [], parent=whole)
        self.assertEqual(self.waste()["builds"], self.NONE)
        # The same bundles with every member cancelled delivered nothing: both count, so the member was the difference.
        self.connection.execute("UPDATE build SET status = 'cancelled' WHERE parent IS NOT NULL")
        self.connection.commit()
        self.assertEqual(self.waste()["builds"], {"count": 2, "runs": 2, "unknown": 0, "usd": 6.0})

    def test_a_skipped_lead_cancelled_later_counts_no_run_after_its_skip(self):
        """Lane review of build/sd-4306: a skipped lead left its bundle in the run that skipped it, yet the
        bundle's later runs (a retry, a fix) still hang on its row, and `_open_run` moves a lead's `run_count`
        with them. Its item, cancelled later, was in the runs up to the one that skipped it and no later one."""
        from sd_db.build import SKIPPED_ALONE

        item, lead = self.ran("Lead skipped in run 1", "cancelled", [(1.0,), (2.0,)])
        self.connection.execute("UPDATE build SET result = ? WHERE id = ?",
                                (f"{SKIPPED_ALONE}run-{lead}-1: no commit carries its trailer", lead))
        self.ran("Member the bundle went on with", "done", [], parent=lead)
        self.cancel(item)
        self.assertEqual(self.waste()["items"], {"count": 1, "runs": 1, "unknown": 0, "usd": 1.0})
        # Skipped in run 2, it was in both.
        self.connection.execute("UPDATE build SET result = ? WHERE id = ?",
                                (f"{SKIPPED_ALONE}run-{lead}-2: no commit carries its trailer", lead))
        self.connection.commit()
        self.assertEqual(self.waste()["items"], {"count": 1, "runs": 2, "unknown": 0, "usd": 3.0})

    def test_a_cancelled_item_counts_no_run_started_after_its_cancel(self):
        """Lane review of build/sd-4306: cancelling a blocked member writes a result with no `ALONE` prefix,
        and the bundle's later fix hangs on the lead it no longer holds. The item's charge stops at its exit:
        a run started after its cancel receipt is not its run. Stamps are parsed, so a zone or a `Z` does not
        reorder them; a run whose start does not read stays counted."""
        _, lead = self.ran("Lead the bundle went on with", "blocked", [(1.0,), (2.0,)])
        member, _ = self.ran("Member cancelled after the lane failed", "blocked", [], parent=lead,
                             result="item 2 moved to done by operator")
        self.cancel(member)                                                     # at 2026-09-05T10:00Z
        start = "UPDATE runner_run SET created_at = ? WHERE id = ?"
        self.connection.execute(start, ("2026-09-05T11:00:00+02:00", f"run-{lead}-1"))  # 09:00Z, before
        self.connection.execute(start, ("2026-09-05T11:00:00Z", f"run-{lead}-2"))       # the later fix
        self.connection.commit()
        self.assertEqual(self.waste()["items"], {"count": 1, "runs": 1, "unknown": 0, "usd": 1.0})
        self.assertEqual(self.waste()["total"], {"runs": 1, "unknown": 0, "usd": 1.0})
        self.connection.execute(start, ("not a time", f"run-{lead}-2"))
        self.connection.commit()
        self.assertEqual(self.waste()["items"], {"count": 1, "runs": 2, "unknown": 0, "usd": 3.0})

    def test_a_delivered_member_cancelled_later_counts_no_fix_that_left_it_out(self):
        """sd:14927: a delivered row stays in its bundle, so a later Retry of the lead hangs on the lead it names and
        moves its `run_count` too, though the Retry left it out. Its item, reopened and cancelled after that
        Retry, was in the runs up to its own row's end alone."""
        _, lead = self.ran("Lead, retried", "blocked", [(1.0,), (2.0,)])
        member, _ = self.ran("Member run 1 delivered", "done", [], parent=lead, ended="2026-09-05T07:00:00Z",
                             result=f"build run run-{lead}-1 enqueued in the lane", run_count=2)
        start = "UPDATE runner_run SET created_at = ? WHERE id = ?"
        self.connection.execute(start, ("2026-09-05T08:00:00+02:00", f"run-{lead}-1"))  # 06:00Z, before its end
        self.connection.execute(start, ("2026-09-05T08:00:00Z", f"run-{lead}-2"))       # after it
        self.cancel(member)                                                             # at 2026-09-05T10:00Z
        self.assertEqual(self.waste()["items"], {"count": 1, "runs": 1, "unknown": 0, "usd": 1.0})
        # A row with no end, or one that does not read, leaves out nothing.
        for ended in (None, "not a time"):
            self.connection.execute("UPDATE build SET ended = ? WHERE item = ?", (ended, member))
            self.connection.commit()
            self.assertEqual(self.waste()["items"], {"count": 1, "runs": 2, "unknown": 0, "usd": 3.0})

    def test_a_cancelled_solo_retry_counts_though_an_earlier_run_delivered_a_member(self):
        """sd:15102: a member run 1 delivered stays `done` in the bundle, and it hid every run of the lead's row, a
        later Retry of the lead alone too. That Retry delivered nothing, so its cost is waste; run 1's is not."""
        _, lead = self.ran("Lead, retried alone, then cancelled", "cancelled", [(1.0,), (2.0,), (4.0,)])
        self.ran("Member run 1 delivered", "done", [], parent=lead,
                 result=f"build run run-{lead}-1 enqueued in the lane")
        self.assertEqual(self.waste()["builds"], {"count": 1, "runs": 2, "unknown": 0, "usd": 6.0})
        # A run that starts at a lane step goes on with the delivery before it: it built nothing of its own.
        self.connection.execute("UPDATE runner_run SET start_step = 'cleaning' WHERE id = ?", (f"run-{lead}-2",))
        self.connection.commit()
        self.assertEqual(self.waste()["builds"], {"count": 1, "runs": 1, "unknown": 0, "usd": 4.0})
        # The last run delivered another member: no run after it, so none is waste.
        self.ran("Member run 3 delivered", "done", [], parent=lead,
                 result=f"build run run-{lead}-3 enqueued in the lane")
        self.assertEqual(self.waste()["builds"], self.NONE)

    def test_a_delivered_member_names_its_run_exactly_and_one_that_names_none_hides_them_all(self):
        _, lead = self.ran("Lead of eleven runs", "cancelled", [(1.0,)] * 11)
        member, _ = self.ran("Member run 1 delivered", "done", [], parent=lead,
                             result=f"build run run-{lead}-1 enqueued in the lane")
        self.assertEqual(self.waste()["builds"]["runs"], 10)
        for result, runs in ((f"build run run-{lead}-11 enqueued in a draft pull request", 0),
                             ("imported: done elsewhere", 0), (None, 0)):
            self.connection.execute("UPDATE build SET result = ? WHERE item = ?", (result, member))
            self.connection.commit()
            self.assertEqual(self.waste()["builds"]["runs"], runs, result)

    def finish(self, item):
        self.connection.execute("UPDATE item SET status = 'done' WHERE id = ?", (item,))
        self.connection.commit()

    def fates(self):
        """Each fate that holds a build, as its count and dollars; the three add up to `builds`."""
        found = self.waste()
        self.assertEqual(sum(part["count"] for part in found["fates"].values()), found["builds"]["count"])
        return {fate: (part["count"], part["usd"]) for fate, part in found["fates"].items() if part["count"]}

    def test_a_cancelled_build_whose_own_branch_landed_is_no_waste(self):
        """sd:16456: a lead finished a blocked build and landed its branch; closing the item cancelled the build."""
        item, _ = self.ran("Landed by a lead", "cancelled", [(4.0,)], result="item 1 moved to done by sd-ship")
        self.finish(item)
        self.entry("a1", self.IN, "failed", item=item)
        self.assertEqual(self.fates(), {"unrecorded": (1, 4.0)})  # an entry that failed landed nothing
        self.entry("a2", self.IN, "merged", item=item, finished_at="2026-09-05T11:00:00Z")
        found = self.waste()
        self.assertEqual((found["builds"], found["total"]), (self.NONE, {"runs": 0, "unknown": 0, "usd": 0.0}))

    def test_a_cancelled_build_shows_who_delivered_its_item_or_that_no_branch_is_on_record(self):
        """sd:16456: another branch, nobody (the item open or cancelled), and no landed branch recorded."""
        other, _ = self.ran("Another branch landed it", "cancelled", [(1.0,)])
        unread, _ = self.ran("Done, no landed branch", "cancelled", [(2.0,)])
        self.ran("Open", "cancelled", [(4.0,)])
        dropped, _ = self.ran("Cancelled", "cancelled", [(8.0,)])
        self.finish(other), self.finish(unread), self.cancel(dropped)
        self.entry("a1", self.IN, "merged", item=other, branch="build/sd-12")  # `build/sd-1` is only its prefix
        self.entry("a2", self.IN, "merged", item=None, slices=[unread], branch="build/sd-12")  # a slice delivers no item
        self.assertEqual(self.fates(), {"elsewhere": (1, 1.0), "unrecorded": (1, 2.0), "nothing": (2, 12.0)})

    def test_a_merge_that_did_not_deliver_the_item_keeps_the_build_in_the_sum(self):
        """sd:16456 review: a slice, an associate-only claim and a delivery still owed each merged and closed nothing."""
        for name, more in (("slice", {"item": None, "slices": [0]}), ("associate-only", {"claim": "associate-only"}),
                           ("pending", {"delivery_pending": True}), ("no claim", {"claim": None})):
            for branch in ("build/sd-1", "build/sd-12"):  # the run's own branch, then another
                with self.subTest(name, branch=branch):
                    item, build = self.ran(f"{name} on {branch}", "cancelled", [(4.0,)])
                    held = {"item": item, **more, **({"slices": [item]} if "slices" in more else {})}
                    self.entry(f"e{item}", self.IN, "merged", branch=branch, finished_at="2026-09-05T11:00:00Z", **held)
                    self.assertEqual((self.fates(), self.waste()["total"]["usd"]), ({"nothing": (1, 4.0)}, 4.0))
                    self.finish(item)
                    self.assertEqual(self.fates(), {"unrecorded": (1, 4.0)})
                    self.connection.execute("UPDATE build SET ended = ? WHERE id = ?", (self.OUT, build))
                    self.connection.commit()

    def test_a_landed_bundle_does_not_hide_a_member_that_did_not_land(self):
        lead, build = self.ran("Lead a person landed", "cancelled", [(1.0,), (2.0,)])
        member, _ = self.ran("Member left out of the landing", "cancelled", [], parent=build)
        self.finish(lead)
        self.entry("a1", self.IN, "merged", item=lead, finished_at="2026-09-05T11:00:00Z")
        self.assertEqual(self.fates(), {"nothing": (1, 3.0)})
        self.finish(member)
        self.assertEqual(self.fates(), {"unrecorded": (1, 3.0)})
        # The member left before run 2 started, so run 2 was the lead's alone, and it landed.
        self.connection.execute("UPDATE runner_run SET created_at = '2026-09-05T10:30:00Z' WHERE run = 2")
        self.connection.execute("UPDATE build SET ended = '2026-09-05T10:40:00Z' WHERE id = ?", (build,))
        self.connection.commit()
        self.assertEqual(self.fates(), {"unrecorded": (1, 1.0)})
        self.entry("a2", self.IN, "merged", item=None, closes=[member], finished_at="2026-09-05T11:00:00Z")
        self.assertEqual(self.fates(), {})

    def test_a_run_started_after_its_branch_landed_is_still_waste(self):
        item, build = self.ran("Landed, then run again", "cancelled", [(1.0,), (2.0,)])
        self.finish(item)
        self.connection.execute("UPDATE runner_run SET created_at = '2026-09-05T09:00:00Z' WHERE run = 1")
        self.entry("a1", self.IN, "merged", item=item, finished_at="2026-09-05T09:30:00Z")
        self.assertEqual(self.fates(), {"elsewhere": (1, 2.0)})
        # One that started at a lane step goes on with that merge.
        self.connection.execute("UPDATE runner_run SET start_step = 'cleaning' WHERE id = ?", (f"run-{build}-2",))
        self.connection.commit()
        self.assertEqual(self.fates(), {})

    def test_a_blocking_round_that_repeats_an_earlier_blocker_is_a_repeat_with_no_spend(self):
        """Ruling on the builder's question: count the rounds that repeated a blocker, by path and summary, and
        show their spend as unknown. The count is the one Review quality shares (`reads.repeat_blockers`,
        sd:12591), so the page's two lines agree."""
        from sd_db.writes import record_state

        def blocking(*summaries):
            return {"status": "blocking", "findings": [
                {"path": "src.py", "line": 3, "severity": "high", "summary": summary, "backend": "codex",
                 "disposition": "blocking"} for summary in summaries]}

        self.assertEqual(self.waste()["rounds"], {"count": 0, "of": 0, "usd": None})
        record_state(self.connection, "checkpoint", key="ship:one", timestamp=self.IN, body={
            "item": 7, "repository": "example/alpha", "branch": "build/sd-7", "passes": [
                {"started_at": "2026-07-01T09:00:00+00:00", "report": blocking("Old crash")},  # before the window
                {"started_at": "2026-09-05T09:00:00+00:00", "report": blocking("Old crash", "Stale head")},
                {"started_at": "2026-09-05T09:10:00+00:00", "report": blocking("Timeout")}]})
        self.assertEqual(self.waste()["rounds"], {"count": 1, "of": 2, "usd": None})
        found = self.doc()
        self.assertEqual((found["waste"]["rounds"]["count"], found["waste"]["rounds"]["of"]),
                         (found["repeats"]["repeated"], found["repeats"]["rounds"]))

    def test_a_second_entry_for_one_repository_and_branch_is_a_lane_retry(self):
        self.entry("a1", "2026-09-01T10:00:00Z")
        self.entry("a2", "2026-09-02T10:00:00Z", "pending")                       # a retry
        self.entry("a3", "2026-09-03T10:00:00Z", "merged")                        # a second retry, which merged
        self.entry("a4", "2026-09-04T10:00:00Z", "pending")                       # a new use of the merged branch
        self.entry("b1", "2026-09-01T10:00:00Z", repository="example/beta")       # another repository's branch
        self.entry("c1", "2026-09-01T10:00:00Z", branch="build/sd-2")             # another branch
        self.entry("d1", self.OUT.replace("+00:00", "Z"), branch="build/sd-3")
        self.entry("d2", "2026-08-02T10:00:00Z", branch="build/sd-3")             # a retry before the window
        self.entry("d3", "2026-09-05T10:00:00Z", branch="build/sd-3")             # a retry of an old entry, in it
        self.assertEqual(self.waste()["retries"], {"count": 3, "unread": 0})

    def test_a_lane_body_that_does_not_read_is_counted_unread_never_a_retry(self):
        self.entry("a1", "2026-09-01T10:00:00Z")
        for n, body in enumerate(("not json", "null", "[]", json.dumps({"repository": "example/alpha"}),
                                  json.dumps({"repository": "example/alpha", "branch": "build/sd-1"}),
                                  json.dumps({"repository": 3, "branch": ["build/sd-1"], "enqueued_at": NOW}),
                                  json.dumps({"repository": "example/alpha", "branch": "build/sd-1",
                                              "enqueued_at": "yesterday"}))):
            self.connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                                    (f"lane:v1:example/alpha:x{n}", NOW, body))
        self.connection.commit()
        self.assertEqual(self.waste()["retries"], {"count": 0, "unread": 7})


class TheDeliveryCost(Fixture):
    """sd:11192: per repo, what each delivered pull request cost, median and p90, split by phase."""

    stamped, entry = ThePhases.stamped, ThePhases.entry

    def delivered(self, n, *, build=0.0, fix=0.0, lane=1.0, built=True, branch=None, commit=None, train=None):
        """Bundle `n`: one build run with a cost row before its report and one after, and a ship review pass;
        `built=False` is a pull request a person built: its lane entry, note and review, no build run.
        `commit` is the merge commit; `train` is the merged entry's train record, as the lane writes it."""
        c, branch, commit = self.connection, branch or f"build/sd-{n}", commit or f"{n}" * 12 + "0" * 28
        lead_item = self.item(f"Lead {n}", kind="task", repo="/repos/phased")
        if built:
            self.built(n, lead_item, branch, build=build, fix=fix)
        self.entry(f"m{n}", lead_item, [("2026-09-06T09:00:00+00:00", "pending", None),
                                        ("2026-09-06T09:05:00+00:00", "running", "prepare"),
                                        ("2026-09-06T09:36:00+00:00", "merged", "merge", train or {})],
                   enqueued="2026-09-06T09:00:00Z", finished="2026-09-06T09:36:00Z", branch=branch, commit=commit)
        receipt = {"item": lead_item, "branch": branch, "repository": "example/phased", "merge_commit": commit,
                   "passes": [{"report": {"outcomes": [{"cost": {"input_tokens": 5, "output_tokens": 2, "usd": lane}}]}}]}
        c.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                  (f"ship:example/phased:{branch}:{n}", "2026-09-06T09:30:00+00:00", json.dumps(receipt)))
        self.stamped(lead_item, "2026-09-06T09:36:30+00:00", f"Landed: merged at {commit[:12]} (head ba9876543210).")
        c.commit()

    def built(self, n, item, branch, *, build, fix):
        from sd_db.writes import create_build

        c = self.connection
        lead = create_build(c, item=item, role="author", status="done", lane="parallel")
        c.execute("UPDATE build SET scope = 'build', queued_at = '2026-09-06T08:00:00+00:00' WHERE id = ?", (lead,))
        c.execute("INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, step, "
                  "review_round, created_at, updated_at) VALUES (?, ?, 1, '/repos/phased', ?, 'fixture', '/w', '/w', "
                  "'enqueued', 1, '2026-09-06T08:02:00+00:00', ?)", (f"ab{n}", lead, branch, NOW))
        self.stamped(item, "2026-09-06T08:12:00+00:00", f"Build run ab{n} report:\nbuilt")
        self.cost("run", "2026-09-06T08:10:00+00:00", role="author", build=lead, pass_=f"ab{n}",
                  tokens_in=10, tokens_out=100, usd=build)
        if fix:
            self.cost("run", "2026-09-06T08:30:00+00:00", role="author", build=lead, pass_=f"ab{n}",
                      tokens_in=1, tokens_out=10, usd=fix)

    def test_a_hand_built_pull_request_counts_with_its_lane_cost_alone(self):
        """Lane review of build/sd-2459: a delivered pull request no build run made is still a delivery."""
        upsert_repo(self.connection, "/repos/phased", remote="https://github.com/example/phased")
        self.delivered(1, build=2.0, fix=3.0)  # 6
        self.delivered(2, lane=4.0, built=False)  # 4, lane alone
        found = metrics_screen.delivery_costs(self.connection, now=NOW, zone=datetime.timezone.utc)
        (repo,) = found["repos"]
        self.assertEqual((repo["prs"], repo["hand"], repo["median"], repo["usd"]), (2, 1, 5.0, 10.0))
        self.assertEqual(repo["phases"], {"build": 2.0, "review": None, "fix": 3.0, "lane": 5.0})
        self.assertEqual(sum(v for v in repo["phases"].values() if v is not None), repo["usd"])

    def receipt(self, key, **fields):
        """Another ship receipt: one review pass that cost 50 USD."""
        body = {"passes": [{"report": {"outcomes": [{"cost": {"input_tokens": 5, "output_tokens": 2, "usd": 50.0}}]}}],
                **fields}
        self.connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                                (f"ship:{key}", "2026-09-06T09:20:00+00:00", json.dumps(body)))
        self.connection.commit()

    def test_two_hand_built_pull_requests_on_one_branch_name_each_cost_their_own_review(self):
        """Lane review of build/sd-2459, round 3: a branch name is not one pull request's."""
        upsert_repo(self.connection, "/repos/phased", remote="https://github.com/example/phased")
        self.delivered(1, lane=4.0, built=False, branch="fix/typo")
        self.delivered(2, lane=6.0, built=False, branch="fix/typo")
        (repo,) = metrics_screen.delivery_costs(self.connection, now=NOW, zone=datetime.timezone.utc)["repos"]
        self.assertEqual((repo["prs"], repo["median"], repo["p90"], repo["usd"]), (2, 5.0, 6.0, 10.0))

    def test_a_built_bundle_costs_no_other_pull_request_on_its_branch_name(self):
        """The same join, for a bundle a build run made: another repository's receipt, and this repository's
        receipt that never merged, share the branch name and are not this delivery's."""
        upsert_repo(self.connection, "/repos/phased", remote="https://github.com/example/phased")
        self.delivered(1, build=2.0)  # 2 + 1 lane
        self.receipt("other", repository="example/other", branch="build/sd-1", merge_commit="1" * 12 + "0" * 28)
        self.receipt("open", repository="example/phased", branch="build/sd-1", phase="reviewed")
        (repo,) = metrics_screen.delivery_costs(self.connection, now=NOW, zone=datetime.timezone.utc)["repos"]
        self.assertEqual((repo["usd"], repo["phases"]["lane"]), (3.0, 1.0))

    def test_a_hand_built_pull_request_costs_no_other_repositorys_review(self):
        upsert_repo(self.connection, "/repos/phased", remote="https://github.com/example/phased")
        self.delivered(2, lane=4.0, built=False)
        self.receipt("other", repository="example/other", branch="build/sd-2", merge_commit="2" * 12 + "0" * 28)
        (repo,) = metrics_screen.delivery_costs(self.connection, now=NOW, zone=datetime.timezone.utc)["repos"]
        self.assertEqual(repo["usd"], 4.0)

    def test_a_repo_of_hand_built_pull_requests_alone_has_no_build_cost(self):
        upsert_repo(self.connection, "/repos/phased", remote="https://github.com/example/phased")
        self.delivered(2, lane=4.0, built=False)
        (repo,) = metrics_screen.delivery_costs(self.connection, now=NOW, zone=datetime.timezone.utc)["repos"]
        self.assertEqual((repo["prs"], repo["phases"]["build"], repo["phases"]["lane"]), (1, None, 4.0))

    def test_a_cost_with_no_price_leaves_the_median_and_is_counted(self):
        """sd:16709: a pull request no record prices is no $0 sample; one priced in part says so."""
        upsert_repo(self.connection, "/repos/phased", remote="https://github.com/example/phased")
        self.delivered(1, lane=None, built=False)  # nothing priced
        zone = datetime.timezone.utc
        every = metrics_screen.delivery_costs(self.connection, now=NOW, zone=zone)["all"]
        self.assertEqual((every["prs"], every["median"], every["p90"], every["usd"], every["phases"]["lane"]), (1, None, None, None, None))
        self.delivered(2, build=2.0, lane=None)  # build alone
        self.delivered(3, build=0.0, lane=0.0)  # free, and known to be
        every = metrics_screen.delivery_costs(self.connection, now=NOW, zone=zone)["all"]
        self.assertEqual((every["prs"], every["median"], every["usd"]), (3, 1.0, 2.0))
        self.assertEqual(every["unpriced"], {"prs": 2, "build": 0, "review": 0, "fix": 0, "lane": 2})
        self.assertEqual((every["phases"]["lane"], every["medians"]["lane"], every["tokens_in"]), (None, 0.0, 35))

    def test_a_pull_request_with_no_ship_receipt_has_an_unknown_lane_cost(self):
        """sd:16709: no receipt is no evidence, where a receipt that holds no pass is a known $0."""
        upsert_repo(self.connection, "/repos/phased", remote="https://github.com/example/phased")
        self.delivered(1, build=1.0)
        self.delivered(2, built=False)
        read = lambda: metrics_screen.delivery_costs(self.connection, now=NOW, zone=datetime.timezone.utc)["all"]  # noqa: E731
        self.connection.execute("UPDATE state SET body = json_set(body, '$.passes', json('[]')) WHERE key LIKE 'ship:%'")
        self.assertEqual([read()[key] for key in ("usd", "median")] + [read()["unpriced"]["lane"]], [1.0, 0.5, 0])
        self.connection.execute("DELETE FROM state WHERE key LIKE 'ship:%'")
        every = read()
        self.assertEqual((every["usd"], every["median"], every["phases"]["lane"], every["unpriced"]["lane"]), (1.0, 1.0, None, 2))

    def test_a_train_keeps_each_member_s_unpriced_count_and_a_run_with_no_cost_row_is_one(self):
        upsert_repo(self.connection, "/repos/phased", remote="https://github.com/example/phased")
        train = {"train_landed": "train/sd-7"}
        self.delivered(1, build=1.0, lane=None, commit="7" * 40, train=train)
        self.delivered(2, build=3.0, commit="8" * 40, train=train)
        self.connection.execute("DELETE FROM cost WHERE pass = 'ab2'")
        self.connection.commit()
        (repo,) = metrics_screen.delivery_costs(self.connection, now=NOW, zone=datetime.timezone.utc)["repos"]
        self.assertEqual((repo["prs"], repo["usd"], repo["unpriced"]),
                         (1, 2.0, {"prs": 1, "build": 1, "review": 0, "fix": 0, "lane": 1}))

    def test_two_pull_requests_read_their_median_and_the_phase_split_sums_to_the_total(self):
        upsert_repo(self.connection, "/repos/phased", remote="https://github.com/example/phased")
        self.delivered(1, build=2.0, fix=3.0)  # 2 + 3 + 1 lane = 6
        self.delivered(2, build=4.0)  # 4 + 1 lane = 5
        found = metrics_screen.delivery_costs(self.connection, now=NOW, zone=datetime.timezone.utc)
        (repo,) = found["repos"]
        self.assertEqual((repo["repo"], repo["prs"], repo["median"], repo["p90"], repo["usd"]), ("phased", 2, 5.5, 6.0, 11.0))
        self.assertEqual(repo["phases"], {"build": 6.0, "review": None, "fix": 3.0, "lane": 2.0})
        self.assertEqual(sum(v for v in repo["phases"].values() if v is not None), repo["usd"])
        self.assertEqual((repo["tokens_in"], repo["tokens_out"]), (31, 214))
        self.assertEqual(self.doc()["costs"]["all"]["prs"], 2)

    def test_a_train_of_two_bundles_is_one_pull_request(self):
        """sd:11387: two bundles one train merged cost one pull request, not two. Each member records its own
        join commit (`sd_lane.land_joined`), so the train's pull request number names it, not a merge commit."""
        upsert_repo(self.connection, "/repos/phased", remote="https://github.com/example/phased")
        claimed = {"train_landing": {"status": "merged", "pull": 7, "merge_commit": "7" * 40}}
        joined = {"train": {"status": "landed", "reconciled": True, "pull": 7}}
        self.delivered(1, build=1.0, commit="7" * 40, train=claimed)  # 1 + 1 lane
        self.delivered(2, build=3.0, commit="8" * 40, train=joined)  # 3 + 1 lane, its own join commit
        self.delivered(3, lane=5.0, built=False, commit="9" * 40, train=joined)  # a hand-built member of the train
        self.delivered(4, build=2.0)  # 2 + 1 lane, its own pull request
        (repo,) = metrics_screen.delivery_costs(self.connection, now=NOW, zone=datetime.timezone.utc)["repos"]
        self.assertEqual((repo["prs"], repo["hand"], repo["usd"]), (2, 0, 14.0))
        self.assertEqual((repo["median"], repo["p90"]), (7.0, 11.0))
        self.assertEqual(repo["phases"], {"build": 6.0, "review": None, "fix": 0.0, "lane": 8.0})

    def test_a_recovered_train_is_one_pull_request(self):
        """Lane review of sd:11387: a runner stop after GitHub merged the train leaves each member only the train's
        branch (`sd_lane.TRAIN_LANDED`) beside its own join commit; that branch names the one pull request."""
        upsert_repo(self.connection, "/repos/phased", remote="https://github.com/example/phased")
        recovered = {"train_landed": "train/sd-7"}
        self.delivered(1, build=1.0, commit="7" * 40, train=recovered)
        self.delivered(2, build=3.0, commit="8" * 40, train=recovered)
        (repo,) = metrics_screen.delivery_costs(self.connection, now=NOW, zone=datetime.timezone.utc)["repos"]
        self.assertEqual((repo["prs"], repo["usd"]), (1, 6.0))

    def test_the_phases_read_the_cost_rows_of_every_bundle_in_one_query(self):
        """sd:15865: each bundle's cost rows were a query of their own, and each walked the cost table: 984 bundles
        and 13 500 cost rows, 0.9 s of a Metrics read. One query serves every bundle of a window; the costs are the same."""
        upsert_repo(self.connection, "/repos/phased", remote="https://github.com/example/phased")
        self.delivered(1, build=2.0, fix=3.0)
        self.delivered(2, build=4.0, fix=1.0)
        ran: list[str] = []
        self.connection.set_trace_callback(ran.append)
        try:
            found = metrics_screen.phases(self.connection, now=NOW, window="7d", zone=datetime.timezone.utc)
        finally:
            self.connection.set_trace_callback(None)
        self.assertEqual(sorted((row["cost"]["phases"]["build"]["usd"], row["cost"]["phases"]["fix"]["usd"], row["cost"]["usd"])
                                for row in found["rows"]), [(2.0, 3.0, 6.0), (4.0, 1.0, 6.0)])
        self.assertEqual(len([sql for sql in ran if "FROM cost WHERE source IN ('run', 'bound')" in sql]), 1)

    def test_one_render_reads_the_ship_receipts_once(self):
        """sd:15852: `phases` read every receipt twice and Costs a third time, and Costs runs `phases` too: five
        reads of 84 MB on 2026-12-25. One read serves a render, through the index's `ship:` range."""
        upsert_repo(self.connection, "/repos/phased", remote="https://github.com/example/phased")
        self.delivered(1, build=2.0, fix=3.0)
        self.delivered(2, lane=4.0, built=False)
        ran: list[str] = []
        self.connection.set_trace_callback(ran.append)
        try:
            doc = metrics_screen.document(self.connection, now=NOW, window="7d")
        finally:
            self.connection.set_trace_callback(None)
        self.assertEqual((doc["costs"]["repos"][0]["usd"], len(doc["phases"]["rows"])), (10.0, 1))
        # `_ship_receipts`' own statement: once for `phases` and Costs, once for `review_costs` (sd:16717). The review
        # streams reduce the receipts apart.
        reads_ = [sql for sql in ran if "key >= 'ship:' AND key < 'ship;' GROUP BY key" in sql]
        self.assertEqual(len(reads_), 2, reads_)
        self.assertEqual(len([sql for sql in ran if "MAX(id)" in sql and "ship" in sql]), 6,
                         "the sixth is Observed activity's, of the receipts saved in its week alone (sd:16702)")
        plan = " ".join(row[3] for row in self.connection.execute("EXPLAIN QUERY PLAN " + reads_[0]))
        self.assertIn("state_by_kind_key (kind=? AND key>? AND key<?)", plan)

    def test_a_failed_read_is_the_parts_error(self):
        with mock.patch.object(reads, "lane_passes_by_merge", side_effect=sqlite3.OperationalError("database is locked")):
            upsert_repo(self.connection, "/repos/phased", remote="https://github.com/example/phased")
            self.delivered(1, build=2.0)
            self.assertEqual(self.doc()["costs"], {"error": "OperationalError: database is locked"})


class TheHealth(Fixture):
    """The weekly KISS audit's numbers (pack sd:6744). NOW is 2026-09-06T12:00Z; the window is 14 days, and last
    week's is the 14 days that ended 2026-08-30T12:00Z."""

    def build_run(self, ident, created, outcome, detail=None, ended=None):
        item = self.item(f"Build {ident}", kind="task")
        build = self.build(item, status="running")
        self.connection.execute("UPDATE build SET scope = 'build' WHERE id = ?", (build,))
        self.connection.execute(
            "INSERT INTO runner_run (id, build, run, branch, owner, work_path, retained_path, created_at,"
            " updated_at, outcome, detail) VALUES (?, ?, 1, 'build/sd-1', 'fixture', '/wt', '/wt', ?, ?, ?, ?)",
            (ident, build, created, ended or created, outcome, detail))
        self.connection.commit()

    def test_the_lane_splits_each_repositorys_failures_by_class(self):
        c = self.connection
        lane_run(c, "a1", "merged", "2026-09-06T10:00:00Z", enqueued="2026-09-06T09:50:00Z")
        lane_run(c, "a2", "failed", "2026-09-05T10:00:00Z", reason=REVIEW)
        lane_run(c, "a3", "failed", "2026-09-04T10:00:00Z", reason=SHARD)
        lane_run(c, "a4", "failed", "2026-09-03T10:00:00Z", reason=CONFLICT)
        lane_run(c, "a5", "cancelled", "2026-08-25T10:00:00Z")      # in both windows: other
        lane_run(c, "a6", "running", None)                           # not ended: not counted
        lane_run(c, "a7", "merged", "2026-08-20T10:00:00Z")          # last week's window only
        found = metrics_screen.health(c, now=NOW)
        self.assertEqual((found["days"], found["now"]["since"], found["last_week"]["until"]),
                         (14, "2026-08-23T12:00:00Z", "2026-08-30T12:00:00Z"))
        self.assertEqual(found["now"]["lane"], [{"repository": "example/alpha", "entries": 5, "review": 1, "gate": 1,
                                                 "other": 2, "failed_percent": 80}])
        self.assertEqual(found["last_week"]["lane"], [{"repository": "example/alpha", "entries": 2, "review": 0,
                                                       "gate": 0, "other": 1, "failed_percent": 50}])

    def test_a_tripped_entry_ran_no_lane_step_and_is_not_unreadable(self):
        """Lane review of pack sd:13602: a tripped entry has no `finished_at`; it ran nothing, as a pending one."""
        lane_run(self.connection, "t1", "tripped", None)
        found = metrics_screen.health(self.connection, now=NOW)
        self.assertEqual((found["unreadable"], found["now"]["lane"]), (0, []))

    def test_gate_failures_count_each_named_suite_in_its_repository(self):
        c = self.connection
        lane_run(c, "a1", "failed", "2026-09-05T10:00:00Z", reason=SHARD)
        lane_run(c, "a2", "failed", "2026-09-05T11:00:00Z", reason=TWO_SHARDS)
        lane_run(c, "a3", "failed", "2026-09-05T12:00:00Z", reason=TARGET, repository="example/beta")
        lane_run(c, "a4", "failed", "2026-09-05T13:00:00Z", reason=MERGE_GATE)
        lane_run(c, "a5", "failed", "2026-09-05T14:00:00Z", reason=REVIEW + " shard x.y: 1s exit=1")
        suites = metrics_screen.health(c, now=NOW)["now"]["gate_suites"]
        self.assertEqual([(s["repository"], s["suite"], s["failures"]) for s in suites],
                         [("example/alpha", "dashboard.tests.test_source_intake", 2),
                          ("example/alpha", "tests.sd_db.test_runner_exec", 1),
                          ("example/beta", "test-workspace", 1),
                          ("example/alpha", "unnamed", 1)])

    def test_builds_count_done_over_ended_and_group_the_reap_reasons(self):
        self.build_run("r1", "2026-09-05T10:00:00+00:00", "done")
        self.build_run("r2", "2026-09-04T10:00:00+00:00", "blocked", "build run r2 ended at step reviewing: the review "
                       "gave no answer twice at fec49dba2b14; see /x")
        self.build_run("r3", "2026-09-03T10:00:00+00:00", "blocked", "build run r3 ended at step reviewing: the review "
                       "gave no answer twice at b9bade984589; see /y")
        self.build_run("r4", "2026-09-02T10:00:00+00:00", "timed_out", "a child ran past 3600 s; its group was ended")
        self.build_run("r5", "2026-09-02T11:00:00+00:00", None)                    # still running: not ended
        self.build_run("r6", "2026-08-01T10:00:00+00:00", "interrupted")           # before both windows
        builds = metrics_screen.health(self.connection, now=NOW)["now"]["builds"]
        self.assertEqual(builds, {"done": 1, "total": 4, "reasons": [
            {"reason": "reviewing: the review gave no answer twice at N", "runs": 2},
            {"reason": "a child ran past N s", "runs": 1}]})

    def test_lead_time_is_enqueue_to_merge_median_and_p90(self):
        for n, minutes in enumerate((10, 20, 30, 40, 100)):
            finished = datetime.datetime(2026, 9, 5, 10, n, tzinfo=datetime.timezone.utc)
            enqueued = finished - datetime.timedelta(minutes=minutes)
            lane_run(self.connection, f"m{n}", "merged", finished.strftime("%Y-%m-%dT%H:%M:%SZ"),
                     enqueued=enqueued.strftime("%Y-%m-%dT%H:%M:%SZ"))
        lane_run(self.connection, "f1", "failed", "2026-09-05T11:00:00Z", reason=REVIEW,
                 enqueued="2026-09-01T11:00:00Z")                            # not merged: no lead time
        lead = metrics_screen.health(self.connection, now=NOW)["now"]["lead_minutes"]
        self.assertEqual(lead, {"merged": 5, "median": 30, "p90": 100})

    def test_a_build_run_counts_in_the_window_it_ended_in(self):
        # pack sd:7005: a run that started before the window and ended in
        # it was left out; one that ended after the window was counted.
        # Last week's window is 2026-08-16T12:00Z to 2026-08-30T12:00Z.
        self.build_run("r1", "2026-08-10T10:00:00+00:00", "done", ended="2026-08-17T10:00:00+00:00")
        self.build_run("r2", "2026-08-29T10:00:00+00:00", "blocked", ended="2026-08-31T10:00:00+00:00")
        builds = metrics_screen.health(self.connection, now=NOW)["last_week"]["builds"]
        self.assertEqual((builds["done"], builds["total"]), (1, 1))

    def test_an_entry_with_a_bad_stamp_is_unreadable_not_fatal(self):
        # pack sd:7005: a null finished_at or a bad enqueued_at raised out
        # of health instead of skipping the one entry.
        lane_run(self.connection, "a1", "merged", "2026-09-05T10:00:00Z", enqueued="not a time")
        lane_run(self.connection, "a2", "failed", None, reason=REVIEW)
        lane_run(self.connection, "a3", "merged", "2026-09-05T11:00:00Z", enqueued="2026-09-05T10:50:00Z")
        found = metrics_screen.health(self.connection, now=NOW)
        self.assertEqual(found["unreadable"], 2)
        self.assertEqual(found["now"]["lead_minutes"], {"merged": 1, "median": 10, "p90": 10})

    def test_sd_reports_health_prints_the_document(self):
        with mock.patch.object(sys, "path", [str(V2.parents[2] / "bin"), str(V2.parents[2] / "lib" / "sd_pack"), *sys.path]):
            import sd_controls
        found = {"days": 14, "unreadable": 0, "now": {}, "last_week": {}}
        parser = argparse.ArgumentParser()
        sd_controls.register(parser.add_subparsers(dest="group"))
        arguments = parser.parse_args(["reports", "health", "--json"])
        output = io.StringIO()
        with mock.patch.object(metrics_screen, "health", return_value=found), \
                mock.patch.object(sd_controls.sd_handoff_rows, "connect"), \
                contextlib.redirect_stdout(output):
            self.assertEqual(arguments.handler(arguments), 0)
        self.assertEqual(json.loads(output.getvalue()), found)


class TheGateRuns(Fixture):
    """CI health and the flaky heads read the lane's entries (sd:5473). NOW is 2026-09-06T12:00Z; the range is 7 days.
    Today lists the flaky heads (pack sd:7663); Metrics carries none."""

    def test_ci_health_counts_each_repositorys_gate_runs_in_the_range(self):
        c = self.connection
        lane_run(c, "a1", "merged", "2026-09-06T10:00:00Z", head="a" * 40)
        lane_run(c, "a2", "prepared", "2026-09-05T10:00:00Z", head="b" * 40)
        lane_run(c, "a3", "failed", "2026-09-04T10:00:00Z", expected="c" * 40, reason=GATE, item=3)
        lane_run(c, "a4", "failed", "2026-09-06T11:00:00Z", reason=REVIEW, item=4)
        lane_run(c, "a5", "failed", "2026-09-03T10:00:00Z", reason=CONFLICT)
        lane_run(c, "a6", "failed", "2026-09-02T10:00:00Z", reason=None, step="runner")
        lane_run(c, "a7", "failed", "2026-09-01T10:00:00Z", reason=MERGE_GATE, step="merge", item=7)
        lane_run(c, "a8", "merged", "2026-08-29T10:00:00Z", head="d" * 40)       # before the range
        lane_run(c, "a9", "running", None)                                       # not ended
        lane_run(c, "a10", "cancelled", "2026-09-05T10:00:00Z")                  # no gate ran
        lane_run(c, "b1", "merged", "2026-09-05T09:00:00Z", repository="example/beta", head="f" * 40)
        ci = self.doc()["ci"]
        self.assertEqual((ci["error"], ci["days"], ci["since"], ci["unreadable"]), ("", 7, "2026-08-30T12:00:00Z", 0))
        rows = {r["repository"]: r for r in ci["repos"]}
        self.assertEqual([r["repository"] for r in ci["repos"]], ["example/alpha", "example/beta"])
        alpha = rows["example/alpha"]
        self.assertEqual({k: alpha[k] for k in ("passed", "gate", "review", "other", "unknown")},
                         {"passed": 2, "gate": 2, "review": 1, "other": 1, "unknown": 1})
        self.assertEqual(alpha["rate"], 0.5)
        self.assertEqual({k: alpha["newest"][k] for k in ("item", "at", "kind")}, {"item": 4, "at": "2026-09-06T11:00:00Z", "kind": "review"})
        self.assertEqual({k: alpha["newest_gate"][k] for k in ("item", "at", "step")}, {"item": 3, "at": "2026-09-04T10:00:00Z", "step": "prepare"})
        self.assertEqual((rows["example/beta"]["passed"], rows["example/beta"]["rate"], rows["example/beta"]["newest"]), (1, 1.0, None))

    def test_a_head_that_failed_its_gate_and_later_passed_at_that_head_is_flaky(self):
        c, h = self.connection, "1" * 40
        lane_run(c, "f1", "failed", "2026-09-04T10:00:00Z", expected=h, reason=GATE, item=9)
        lane_run(c, "f2", "failed", "2026-09-04T12:00:00Z", expected=h, reason=GATE, item=9)
        lane_run(c, "f3", "merged", "2026-09-04T14:00:00Z", head=h, item=9)
        # Not flaky: a pass in another repository, a new commit, a pass before the failure, a review stop.
        lane_run(c, "g1", "merged", "2026-09-04T15:00:00Z", repository="example/beta", head=h, item=9)
        lane_run(c, "g2", "failed", "2026-09-03T10:00:00Z", expected="2" * 40, reason=GATE, item=10)
        lane_run(c, "g3", "merged", "2026-09-03T12:00:00Z", head="3" * 40, expected="2" * 40, item=10)
        lane_run(c, "g4", "merged", "2026-09-02T10:00:00Z", head="4" * 40, item=11)
        lane_run(c, "g5", "failed", "2026-09-02T12:00:00Z", expected="4" * 40, reason=GATE, item=11)
        lane_run(c, "g6", "failed", "2026-09-01T10:00:00Z", expected="5" * 40, reason=REVIEW, item=12)
        lane_run(c, "g7", "merged", "2026-09-01T12:00:00Z", head="5" * 40, item=12)
        self.assertEqual(metrics_screen.flaky(c, NOW)[0], [{"repository": "example/alpha", "item": 9, "title": "Item 9", "head": h,
                                                            "failed": ["2026-09-04T10:00:00Z", "2026-09-04T12:00:00Z"],
                                                            "passed": "2026-09-04T14:00:00Z", "status": "merged",
                                                            "runs": [{"entry": "f1", "at": "2026-09-04T10:00:00Z", "status": "failed", "log": "", "host": ""},
                                                                     {"entry": "f2", "at": "2026-09-04T12:00:00Z", "status": "failed", "log": "", "host": ""}],
                                                            "pass_run": {"entry": "f3", "at": "2026-09-04T14:00:00Z", "status": "merged", "log": "", "host": ""}}])

    def test_metrics_carries_no_flaky_head_and_its_badge_counts_none(self):
        """pack sd:7663: the flaky heads moved to Today's Needs you; Metrics keeps CI health alone."""
        c, h = self.connection, "1" * 40
        lane_run(c, "f1", "failed", "2026-09-04T10:00:00Z", expected=h, reason=GATE, item=9)
        lane_run(c, "f2", "merged", "2026-09-04T14:00:00Z", head=h, item=9)
        doc = self.doc()
        self.assertNotIn("flaky", doc["ci"])
        self.assertEqual(doc["attention"], metrics_screen._attention(doc["usage"], doc["trend"]))
        page = (PLUGIN / "metrics.html").read_text(encoding="utf-8")
        self.assertNotIn('id="flaky-', page)
        self.assertNotIn(".flaky", METRICS_JS)

    def test_a_lane_read_that_fails_is_its_error_and_never_zeros(self):
        with mock.patch.object(metrics_screen.lane_rows, "lane_rows", side_effect=sqlite3.OperationalError("database is locked")):
            doc = self.doc()
        self.assertEqual(doc["ci"], {"error": "OperationalError: database is locked"})
        self.assertEqual(doc["usage"]["error"], "")

    def test_an_entry_that_is_not_a_lane_entry_is_counted_unreadable_not_a_run(self):
        lane_run(self.connection, "a1", "merged", "2026-09-06T10:00:00Z", head="a" * 40)
        for key, body in (("x", "not json"), ("y", "[1]"), ("z", json.dumps({"status": "merged", "finished_at": "yesterday"}))):
            self.connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                                    (f"lane:v1:example/alpha:{key}", NOW, body))
        self.connection.commit()
        ci = self.doc()["ci"]
        self.assertEqual((ci["unreadable"], [r["passed"] for r in ci["repos"]]), (3, [1]))

    def test_an_empty_range_has_no_repository_and_no_flaky_head(self):
        lane_run(self.connection, "old", "merged", "2026-08-01T10:00:00Z", head="a" * 40)
        ci = self.doc()["ci"]
        self.assertEqual((ci["error"], ci["repos"], ci["unreadable"]), ("", [], 0))
        self.assertEqual(metrics_screen.flaky(self.connection, NOW), ([], 0))

    def test_the_gate_phrases_and_codes_are_the_pinned_packs_refusals(self):
        # A pack that rewords a gate refusal would file every gate failure as "other": the pinned source must say each.
        pack = Path(reads.__file__).resolve().parents[2]
        source = "\n".join(p.read_text(encoding="utf-8")
                           for folder in (pack / "bin", pack / "lib" / "sd_pack") for p in sorted(folder.glob("sd_*.py")))
        self.assertIn('return "the repository gate failed"', source)  # gate_failed_words (sd:13239)
        self.assertIn('raise Refusal(f"repo.ci is local and {CONTEXT} is failure on', source)
        self.assertIn('LOCAL_GATE_CONTEXT = "sd/local-gate"', source)
        for phrase in ("the repository gate failed", "sd/local-gate is failure on"):
            self.assertRegex(phrase, metrics_screen.GATE_FAILED)
        # pack sd:7412: a code is a refusal's literal `code="..."` or a named constant, as `gate_failed` now is.
        for code in (*metrics_screen.GATE_CODES, metrics_screen.SLOT_WAIT):
            self.assertRegex(source, rf'(?m)code="{code}"|^[A-Z_]+ = "{code}"$')

    def test_a_slot_wait_that_ran_out_ran_no_gate(self):
        """pack sd:7412: a lane before it fails a `gate_slot_wait` entry with the gate's refusal text, but no check
        ran, so it is no gate run: it does not lower the pass rate."""
        lane_run(self.connection, "a1", "merged", "2026-09-06T10:00:00Z", head="a" * 40)
        lane_run(self.connection, "a2", "failed", "2026-09-05T10:00:00Z", reason=GATE, code="gate_slot_wait")
        alpha = self.doc()["ci"]["repos"][0]
        self.assertEqual((alpha["gate"], alpha["other"], alpha["rate"]), (0, 1, 1.0))


class TheSixMonths(Fixture):
    """pack sd:7208: the 6mo range. NOW is 2026-09-06, so its months are 2026-04 to 2026-09, this one to date."""

    def setUp(self):
        super().setUp()
        self.cost("run", "2026-07-15T10:00:00Z", provider="kimi", bill="capped", role="author", usd=5)
        self.cost("meter", "2026-05-20T10:00:00Z", provider="claude", bill="plan", window_minutes=10080, used_percent=50)
        self.cost("run", "2026-08-20T10:00:00Z", provider="claude", bill=None, role="author", usd=7)

    def ranged(self):
        return metrics_screen.document(self.connection, now=NOW, span="6mo")

    def test_spend_is_each_months_dollars_by_bill_and_a_month_with_no_rows_is_marked(self):
        spend = self.ranged()["ranged"]["spend"]
        self.assertEqual(spend["bills"], [{"name": "capped", "cost_basis": "company"}, {"name": "plan", "cost_basis": "plan"}])
        self.assertEqual([(m["month"], m["rows"], m["spent"], m["unbilled"], m["bills"]) for m in spend["months"]], [
            ("2026-04", False, 0.0, None, {"capped": 0.0, "plan": 0.0}),
            ("2026-05", False, 0.0, None, {"capped": 0.0, "plan": 0.0}),   # a meter reading is not a dollar row
            ("2026-06", False, 0.0, None, {"capped": 0.0, "plan": 0.0}),
            ("2026-07", True, 5.0, None, {"capped": 5.0, "plan": 0.0}),
            ("2026-08", True, 7.0, 7.0, {"capped": 0.0, "plan": 0.0}),    # a row on no bill is a row and its dollars
            ("2026-09", True, 80.0, None, {"capped": 80.0, "plan": 0.0})])

    def test_an_open_hold_on_no_bill_is_no_row_in_an_empty_month(self):
        """pack sd:7229: the read's roles carry every open hold whatever its month, so one on no bill made each empty
        month read $0 spent, not no rows."""
        self.cost("reserved", "2026-05-02T10:00:00Z", provider="claude", bill=None, role="author", usd=2, call_id="old")
        months = self.ranged()["ranged"]["spend"]["months"]
        self.assertEqual([(m["month"], m["rows"], m["unbilled"]) for m in months], [
            ("2026-04", False, None), ("2026-05", False, None), ("2026-06", False, None),
            ("2026-07", True, None), ("2026-08", True, 7.0), ("2026-09", True, None)])

    def test_each_month_is_sd_usage_s_own_read_and_there_are_six(self):
        months = []
        real = usage.read

        def counted(connection, *, month=None, now=None):
            months.append(month)
            return real(connection, month=month, now=now)

        with mock.patch.object(usage, "read", side_effect=counted):
            spend = self.ranged()["ranged"]["spend"]
        self.assertEqual([m for m in months if m], ["2026-04", "2026-05", "2026-06", "2026-07", "2026-08", "2026-09"])
        for month in spend["months"]:
            read = real(self.connection, month=month["month"], now=NOW).document()
            self.assertEqual((month["spent"], month["unbilled"]), (read["spent"], read["unbilled"]))

    def test_the_months_cross_a_year(self):
        doc = metrics_screen.document(self.connection, now="2027-02-10T12:00:00Z", span="6mo")["ranged"]
        self.assertEqual((doc["months"], doc["since"]), (["2026-09", "2026-10", "2026-11", "2026-12", "2027-01", "2027-02"],
                                                          "2026-09-01T00:00:00Z"))

    def test_providers_and_ci_read_the_six_months_and_the_lamps_keep_7_days(self):
        lane_run(self.connection, "old", "failed", "2026-08-01T10:00:00Z", expected="a" * 40, reason=GATE)
        lane_run(self.connection, "again", "merged", "2026-08-02T10:00:00Z", head="a" * 40)
        doc = self.ranged()
        week = self.doc()
        scorecard = {r["provider"]: r["usd"] for r in doc["ranged"]["scorecard"]["rows"]}
        self.assertEqual(scorecard["kimi"], 85.0)
        self.assertEqual({r["provider"]: r["usd"] for r in doc["scorecard"]["rows"]}["kimi"], 80.0)
        ci = doc["ranged"]["ci"]
        self.assertEqual((ci["since"], [(r["repository"], r["passed"], r["gate"]) for r in ci["repos"]]),
                         ("2026-04-01T00:00:00Z", [("example/alpha", 1, 1)]))
        self.assertEqual((doc["ci"], doc["attention"], doc["range"], week["range"]), (week["ci"], week["attention"], "6mo", "7d"))
        self.assertNotIn("ranged", week)

    def test_a_range_part_that_fails_is_its_error_and_the_rest_still_answer(self):
        with mock.patch.object(reads, "scorecard", side_effect=sqlite3.OperationalError("database is locked")):
            doc = self.ranged()
        self.assertEqual(doc["ranged"]["scorecard"], {"error": "OperationalError: database is locked"})
        self.assertEqual((doc["ranged"]["spend"]["error"], doc["ranged"]["ci"]["error"]), ("", ""))

    def test_an_unknown_range_is_refused(self):
        with self.assertRaises(ValueError):
            metrics_screen.document(self.connection, now=NOW, span="30d")


class TheControls(Controlled):
    def test_the_controls_carry_the_revision_the_routes_check_and_each_bills_write(self):
        controls = self.doc()["controls"]
        self.assertEqual(controls["revision"], provider_controls.snapshot(self.connection)["revision"])
        self.assertEqual(controls["orders"], {"author": ["claude", "kimi"], "reviewer": ["kimi", "claude"], "fallback": []})
        self.assertEqual([(p["name"], p["enabled"]) for p in controls["providers"]], [("claude", True), ("kimi", True)])
        self.assertEqual({b["name"]: (b["cap_usd_month"], b["write"], b["why"]) for b in controls["bills"]},
                         {"capped": (100.0, "set", ""), "plan": (None, "set", ""),
                          "sub": (None, "", "a 'start' entry is billed to it, so no cap can be set")})

    def test_a_legacy_cap_on_a_start_bill_takes_the_clear_alone(self):
        self.doc()  # the first read seeds the `sub` row
        with self.connection:
            self.connection.execute("UPDATE bill SET cap_usd_month = 5.0 WHERE name = 'sub'")
        controls = self.doc()["controls"]
        sub = next(b for b in controls["bills"] if b["name"] == "sub")
        self.assertEqual((sub["cap_usd_month"], sub["write"]), (None, "clear"))
        self.assertIn("holds a cap of $5.00 that nothing enforces", sub["why"])
        self.assertEqual(len(controls["warnings"]), 1)

    def test_a_bill_name_the_route_does_not_take_has_no_write(self):
        self.assertEqual(metrics_screen._writes("a/b", set(), {}), ("", "its name is outside what the cap route accepts"))


class TheWrites(BrowserSession):
    """The revision the served `/api/metrics` read, posted back to the routes: the page's writes end to end."""

    def setUp(self):
        super().setUp()
        with_built_ins(self)
        (self.path.parent / "providers.yaml").write_text(REGISTRY)

    def controls(self):
        status, _, body = self.request("/api/metrics", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        return json.loads(body)["controls"]

    def test_the_cap_lands_on_the_read_revision_and_a_second_post_of_it_is_stale(self):
        read = self.controls()
        status, _, answer = self.post("/api/metrics/cap", {"bill": "capped", "revision": read["revision"], "cap_usd_month": 50})
        self.assertEqual(status, 200, answer)
        self.assertEqual(self.connection.execute("SELECT cap_usd_month FROM bill WHERE name = 'capped'").fetchone()[0], 50.0)
        before = self.snapshot()
        self.assertEqual(self.post("/api/metrics/cap", {"bill": "capped", "revision": read["revision"], "cap_usd_month": 60})[0], 409)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.controls()["revision"], answer["revision"])

    def test_a_cap_on_a_bill_that_is_no_name_is_refused_before_the_store(self):
        """sd:16362: the bill left the address for the body, so its type and shape are checked there."""
        read, before = self.controls(), self.snapshot()
        for bill in (None, 7, ["capped"], {"name": "capped"}, "", "a/b", "capped\n", "x" * 201):
            with self.subTest(bill=bill):
                status, _, answer = self.post("/api/metrics/cap", {"bill": bill, "revision": read["revision"], "cap_usd_month": 5})
                self.assertEqual((status, answer["error"]), (400, "That is not a bill name."))
        self.assertEqual(self.post("/api/metrics/cap", {"revision": read["revision"], "cap_usd_month": 5})[0], 400)
        self.assertEqual(self.snapshot(), before)

    def test_configure_lands_on_the_read_revision_and_a_refusal_writes_nothing(self):
        read = self.controls()
        before = self.snapshot()
        refused = {"revision": read["revision"], "enabled": {"claude": True, "kimi": True}, "orders": {"author": ["kimi"], "reviewer": ["kimi"]}}
        self.assertEqual(self.post("/api/metrics/providers", refused)[0], 400)
        self.assertEqual(self.snapshot(), before)
        status, _, answer = self.post("/api/metrics/providers", {**refused, "orders": {"author": ["kimi", "claude"], "reviewer": ["claude", "kimi"]}})
        self.assertEqual(status, 200, answer)
        self.assertEqual(self.controls()["orders"], {"author": ["kimi", "claude"], "reviewer": ["claude", "kimi"], "fallback": []})


class ThePage(BrowserSession):
    def setUp(self):
        super().setUp()
        with_built_ins(self)

    def off(self):
        """Every built-in plugin turned off, and the dashboard started again."""
        built_ins_off()
        plugins.install()

    def test_off_each_address_the_page_declares_answers_404(self):
        """sd:16362: Metrics is a built-in plugin. The addresses are the page's own: its route, reads, writes and files."""
        [page] = [page for page in v2.registry.PAGES if page.section == "Metrics"]
        assets = re.findall(r'"(/ui/[^"?]*(?:metrics|lane-runs|settled)\.(?:js|css))', self.request("/metrics")[2])
        self.assertEqual(len(assets), 4)
        reads = [*page.routes, *(entry.path for entry in page.api if entry.read), *assets]
        writes = [entry.path for entry in page.api if entry.write]

        def answers():
            return ([self.request(path, headers={"Cookie": self.cookie})[0] for path in reads],
                    [self.post(path, {})[0] for path in writes])

        self.assertEqual(answers(), ([200] * 8, [400] * 2))
        self.off()
        self.assertEqual(answers(), ([404] * 8, [404] * 2))

    def test_the_older_write_addresses_answer_404(self):
        """Design of sd:15816: an address moves to its plugin's prefix, and the old one is gone with no redirect."""
        for path in ("/api/providers/configure", "/api/bills/capped/cap"):
            with self.subTest(path=path):
                self.assertEqual(self.post(path, {})[0], 404)

    def test_off_the_rail_draws_no_metrics_entry(self):
        """sd:16362: the rail's markup from the served sections, by address."""
        def rail():
            _, nav = TheRail().rail(before=self.request("/ui/sections.js")[2])
            return re.findall(r'<a href="([^"]*)" data-section="(Metrics)"', nav)

        self.assertEqual(rail(), [("/metrics", "Metrics")])
        self.off()
        self.assertEqual(rail(), [])

    def test_the_route_answers_under_the_shared_policy(self):
        status, headers, body = self.request("/metrics")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Security-Policy"], server.CSP)
        self.assertIn("<title>Metrics · system</title>", body)
        self.assertEqual(Refused(body).found, [])
        scripts = re.findall(r'<script src="/ui/([^"?]+)', body)
        self.assertEqual(scripts, ["theme.js", "markup.js", "annunciator-strip.js", "icons.js", "sections.js", "read.js", "metrics/metrics.js", "metrics/lane-runs.js", "metrics/settled.js", "shell.js"])
        for path in re.findall(r'(?:src|href)="(/ui/[^"]+)"', body):
            self.assertEqual(self.request(path)[0], 200, path)

    def test_the_data_route_needs_a_session_and_takes_a_range_alone(self):
        self.assertEqual(self.request("/api/metrics")[0], 403)
        cookie = {"Cookie": self.cookie}
        for query in ("range=30", "range=6mo&x=1", "range=6mo&range=7d", "x=1"):
            self.assertEqual(self.request(f"/api/metrics?{query}", headers=cookie)[0], 400, query)
        status, _, body = self.request("/api/metrics", headers=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["numbers"]["error"], "")
        self.assertNotIn("ranged", json.loads(body))
        status, _, body = self.request("/api/metrics?range=6mo", headers=cookie)
        self.assertEqual((status, json.loads(body)["range"], len(json.loads(body)["ranged"]["months"])), (200, "6mo", 6))

    def test_the_data_route_takes_one_month(self):
        """pack sd:7524: the month Operations Usage's picker read, as ?month=YYYY-MM, alone or with the range."""
        cookie = {"Cookie": self.cookie}
        for query in ("month=soon", "month=2026-08&month=2026-07", "month=", "month=2026-8"):
            self.assertEqual(self.request(f"/api/metrics?{query}", headers=cookie)[0], 400, query)
        for query in ("month=2026-08", "range=6mo&month=2026-08"):
            status, _, body = self.request(f"/api/metrics?{query}", headers=cookie)
            self.assertEqual((status, json.loads(body)["usage"]["month"]), (200, "2026-08"), query)

    def test_the_rail_opens_metrics_at_its_page(self):
        self.assertEqual(v2.SECTIONS["Metrics"], "/metrics")


METRICS_SHELL = r"""
window.shell.row = () => null;
window.shell.pages = { Tasks: '/tasks' };
OUT.shown = []; window.shell.view = { show: id => { OUT.shown.push(id); return true; }, current: () => 'spend', count() {} };
// A section's own slot (shell.state(s, 'state-<section>'), sd:9318) is recorded with its id.
OUT.slots = []; const pageState = window.shell.state;
window.shell.state = (s, at) => at ? OUT.slots.push([at, s && s.kind]) : pageState(s);
"""


class TheScript(Controlled):
    """metrics.js against the document `metrics_screen` builds from the fixture database."""

    def run_page(self, body, doc=None, status=200, before="", after=""):
        doc = doc if doc is not None else self.doc()
        script = (STAND_IN + before + MARKUP_JS + "\nconst mk = window.markup.html;\n" + SHELL + METRICS_SHELL + READ_SHELL
                  + f"\nvar DOC = {json.dumps(doc)}, STATUS = {status};\n"
                  + "ANSWER = (path, body) => path === '/api/metrics' ? [STATUS, DOC] : [404, { error: 'no answer' }];\n"
                  + METRICS_JS + after + "\nvar R = {};\n(async () => { try {\n(WIN_LISTENERS.DOMContentLoaded || []).forEach(f => f());\n"
                  + "(DOC_LISTENERS.DOMContentLoaded || []).forEach(f => f());\nawait flush();\n"
                  + body + "\n} catch (e) { OUT.error = String(e) + ' ' + e.stack; } })();\n"
                  + "function run() { OUT.R = R; OUT.toasts = OUT.toasts.map(t => [t.msg, !!t.undo]); return JSON.stringify(OUT); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script],
                                capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertIsNone(out["error"])
        return out

    SETTLED = {"read": "2026-01-20T12:00:00Z", "github_dates": True,
               "settled": [{"repo": "example-org/system", "merged": 3, "closed": 1}, {"repo": "example-org/tools", "merged": 0, "closed": 2}],
               "settled_other": {"internal": {"merged": 1, "closed": 0}, "external": {"merged": 0, "closed": 4}},
               # The read's own hour on other days, so each is one whole local day apart in any zone.
               "settled_recent": [{"at": "2026-01-20T12:00:00Z", "how": "merged"}, {"at": "2026-01-19T12:00:00Z", "how": "merged"},
                                  {"at": "2026-01-19T12:00:00Z", "how": "closed"}, {"at": "2025-12-24T12:00:00Z", "how": "merged"},
                                  {"at": "2025-12-01T12:00:00Z", "how": "closed"}],
               "settled_older": {"internal": 2, "external": 1}, "settled_undated": {"internal": 1}}
    #: The page with settled.js loaded; `showView('settled')` is the shell's switch to the view, and the two charts keep their labels.
    SETTLED_PAGE = """var SHOWN = 'spend'; window.shell.view.current = () => SHOWN;
['tp', 'bars'].forEach(id => { const e = document.getElementById(id); e.attrs = {}; e.setAttribute = (k, v) => { e.attrs[k] = v; }; });
const showView = id => { SHOWN = id; document.dispatchEvent(new CustomEvent('shell:view', { detail: { id } })); };
"""
    SETTLED_READ = ("R.tally = ELS['settled-tally'].textContent; R.note = ELS['tp-note'].textContent; R.tp = ELS.tp.html; R.days = ELS.tp.attrs['aria-label'];"
                    " R.bars = ELS.bars.html; R.repos = ELS.bars.attrs['aria-label'];")

    def settled(self, body, page=None, status=200):
        answer = (f"\n{{ const was = ANSWER; ANSWER = (path, body) => path === '/api/contributions/page'"
                  f" ? [{status}, {json.dumps(self.SETTLED if page is None else page)}] : was(path, body); }}\n")
        return self.run_page(body, after=self.SETTLED_PAGE + answer + (PLUGIN / "static" / "settled.js").read_text(encoding="utf-8"))

    def test_settled_reads_the_contributions_when_it_first_shows_and_counts_them(self):
        """sd:15977: Settled is a view of Metrics; it was Reports' GitHub Settled."""
        out = self.settled("R.before = OUT.gets.slice(); showView('settled'); await flush(); " + self.SETTLED_READ
                           + " showView('spend'); await flush(); showView('settled'); await flush();")
        r = out["R"]
        self.assertEqual(r["before"], ["/api/metrics"], "the view reads nothing until it shows")
        self.assertEqual(out["gets"], ["/api/metrics", "/api/contributions/page"], "showing it again reads nothing more")
        # 6 named rows and 5 the document folded into other repositories.
        self.assertEqual(r["tally"], "11 rows · 4 merged · 7 closed")
        self.assertRegex(r["days"], r"^3 merged and 1 closed from \w{3} \d+ to \w{3} \d+; busiest day \w{3} \d+ with 2$")
        self.assertEqual(len(re.findall(r'<rect class="m"', r["tp"])), 28)
        self.assertEqual(len(re.findall(r": 1 merged, 1 closed</title>", r["tp"])), 1)
        # One row settled before the 28 days, beside the three the document already counted as older.
        self.assertIn("4 settled before this window.", r["note"])
        self.assertIn("1 settled row has no merge or close date.", r["note"])
        self.assertEqual(r["repos"], "Settled contributions per repository: example-org/system 4, example-org/tools 2, other repositories 5")
        self.assertIn('<span class="name" title="example-org/system">example-org/system</span><span class="v">4</span>', r["bars"])
        self.assertIn('width="80.0%"', r["bars"], "a bar is its share of the longest")

    def test_settled_says_what_it_cannot_show(self):
        cases = (({**self.SETTLED, "github_dates": False}, 200, "Settle dates not recorded", "update the command pack"),
                 ({"read": "2026-01-20T12:00:00Z", "github_dates": True, "settled": []}, 200, r"^0 merged and 0 closed from ", "days are local"),
                 ({"error": "no such table: contribution"}, 500, "Settle dates not read", ""))
        for page, status, days, note in cases:
            with self.subTest(days=days):
                r = self.settled("showView('settled'); await flush(); " + self.SETTLED_READ, page=page, status=status)
                self.assertRegex(r["R"]["days"], days)
                self.assertIn(note, r["R"]["note"])
        self.assertEqual((r["R"]["tally"], r["R"]["repos"], r["R"]["bars"]), ("", "Settled contributions not read", ""))
        self.assertIn(["state-settled", "error"], r["slots"])
        empty = self.settled("showView('settled'); await flush(); " + self.SETTLED_READ, page=cases[1][0])["R"]
        self.assertEqual((empty["tally"], empty["repos"]), ("0 rows · 0 merged · 0 closed", "No settled contributions"))
        self.assertIn("none in this window", empty["tp"])
        self.assertIn('<span class="name">No settled rows</span>', empty["bars"])

    def test_read_again_reads_the_view_that_shows(self):
        out = self.settled("await window.PAGE_AGAIN.run(); await flush(); R.list = OUT.gets.slice();"
                           " showView('settled'); await flush(); await window.PAGE_AGAIN.run(); await flush();")
        self.assertEqual(out["R"]["list"], ["/api/metrics", "/api/metrics"])
        self.assertEqual(out["gets"][2:], ["/api/contributions/page", "/api/contributions/page"])

    def test_settled_ends_the_readings_selection_and_a_reading_view_takes_it_back(self):
        """Batch review of sd:15969: a bill picked on Spend stayed selected on Settled, with its Cap command armed; and the
        Metrics read that ended while Settled showed filled Details with a reading."""
        out = self.settled("""const C = window.shell.commands, was = C.select; R.sel = []; C.select = id => { R.sel.push(id); return was(id); };
PAGE_LIST.select('bill:capped'); R.bill = R.sel.at(-1);
showView('settled'); await flush(); R.settled = [R.sel.at(-1), ELS.details.html, PAGE_LIST.when()];
showView('flow'); R.back = [R.sel.at(-1), PAGE_LIST.when()]; R.det = ELS.details.html;
window.PAGE_AGAIN.run(); showView('settled'); const n = R.sel.length; await flush(); R.late = [ELS.details.html, R.sel.length - n];""")["R"]
        self.assertEqual(out["bill"], "bill:capped")
        self.assertIsNone(out["settled"][0])
        self.assertIn("Nothing to select here", out["settled"][1])
        self.assertEqual((out["settled"][2], out["back"]), (False, [out["bill"], True]))
        self.assertIn("<h2>", out["det"])
        self.assertEqual(out["late"], [out["settled"][1], 0], "a read that ends under Settled leaves its Details alone")

    def test_the_settled_view_shows_without_the_readings_strip_and_the_range(self):
        """sd:15977: the strip and the range and month picks are the four readings views'; Settled counts 28 days of its own."""
        page = (PLUGIN / "metrics.html").read_text(encoding="utf-8")
        readings = 'data-views="cost flow review spend"'
        self.assertIn(f"<annunciator-strip {readings}>", page)
        self.assertIn(f'<div {readings}><div id="state" hidden></div></div>', page, "the readings' state is not Settled's")
        self.assertRegex(page, f'<div class="filters toolbar-2" id="filterbar" {readings}')
        self.assertIn({"id": "settled", "label": "Settled"}, v2.plugins.page_views(PLUGIN / "metrics.html"))

    def test_every_command_is_registered_with_the_design_id_risk_and_key(self):
        out = self.run_page("R.reg = REG.map(c => [c.id, c.on, c.risk, c.key, c.executes]);")
        self.assertEqual(out["R"]["reg"], [["providers.configure", "provider", "undo", "f", True],
                                           ["bill.cap", "bill", "undo", "p", True]])

    def test_the_badge_rule_lights_what_the_lamps_light(self):
        # sd:3446: the rule is the server's, and every page's rail shows it; it must count the cells metrics.js lights.
        def lit(doc):
            lamps = self.run_page("R.lamps = ELS.annunciator.html;", doc)["R"]["lamps"]
            states = re.findall(r'data-cell="[\w-]+"[^>]*data-state="(\w+)"', lamps)
            worst = "warning" if "warning" in states else "caution" if "caution" in states else "ok"
            return worst, states.count(worst) if worst != "ok" else 0

        counted = []
        for used, bound in ((80, False), (100, True), (40, False), (None, True)):
            doc = self.doc()
            for meter in doc["usage"]["meter"]:
                meter["used_percent"] = used
            doc["usage"]["bound"] = [{"bill": "example"}] if bound else []
            doc["attention"] = metrics_screen._attention(doc["usage"], doc["trend"])
            self.assertEqual(lit(doc), (doc["attention"]["state"], doc["attention"]["n"]), (used, bound))
            counted.append(doc["attention"]["state"])
        self.assertEqual(counted, ["caution", "warning", "ok", "caution"])
        self.assertEqual(metrics_screen._attention({"error": "OSError: locked"}, {}),
                         {"state": "unknown", "n": 0, "what": "readings not read"})

    def test_each_cell_is_a_reading_or_unknown_with_its_reason(self):
        out = self.run_page("R.lamps = ELS.annunciator.html;")
        self.assertEqual(out["gets"], ["/api/metrics"])
        lamps = out["R"]["lamps"]
        self.assertRegex(lamps, r'data-cell="spend" data-ev="spend" data-view="spend" data-state="ok".*?<b>\$80.00</b>')
        self.assertRegex(lamps, r'data-cell="w-claude" data-ev="win:claude:10080" data-view="spend" data-state="caution".*?<b>80%</b> used')
        self.assertRegex(lamps, r'data-cell="ci" data-ev="ci" data-view="flow" data-state="unknown".*?no gate run')
        self.assertEqual(out["attention"][-1], {"state": "caution", "n": 1, "what": "readings past a threshold"})
        self.assertIsNone(out["states"][-1])

    def test_two_windows_of_one_length_are_told_apart_by_name(self):
        """sd:16424: a provider with two weekly windows drew two tiles and two bars with one label and one id, so a
        click on either showed one of them. Each carries its window's name; a lone window keeps the plain label."""
        self.connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('heartbeat', 'usage:kimi', ?, ?)", (
            NOW, json.dumps({"status": "ok", "read_at": "2026-09-06T11:50:00Z", "windows": [
                {"name": "general", "window_minutes": 240, "used_percent": 5},
                {"name": "general weekly", "window_minutes": 10080, "used_percent": 20},
                {"name": "video <b>", "window_minutes": 10080, "used_percent": 30}]})))
        self.connection.commit()
        r = self.run_page("""R.lamps = ELS.annunciator.html; R.windows = ELS.windows.html;
open('win:kimi:10080:general weekly'); R.general = ELS.details.html; open('win:kimi:10080:video <b>'); R.video = ELS.details.html;""")["R"]
        for label, at in (("claude week", "claude:10080"), ("kimi general weekly", "kimi:10080:general weekly"),
                          ("kimi video &lt;b&gt;", "kimi:10080:video &lt;b&gt;")):
            self.assertEqual(r["lamps"].count(label), 1, label)
            self.assertEqual(r["lamps"].count(f'data-ev="win:{at}"'), 1, at)
            self.assertEqual(r["windows"].count(f'data-ev="win:{at}"'), 1, at)
        self.assertNotIn("kimi week", r["lamps"])
        cells = re.findall(r'data-cell="(w-[^"]+)"', r["lamps"])
        self.assertEqual((len(cells), len(set(cells))), (3, 3), "a click finds its tile by this id")
        self.assertIn("<small>general weekly · 10080 min window</small>", r["windows"])
        self.assertIn("<small>240 min window</small>", r["windows"])
        self.assertIn("20%", r["general"])
        self.assertIn("30%", r["video"])

    def test_the_spend_lamp_counts_a_row_on_no_bill(self):
        """pack sd:7219: a start session's row may name no bill; the month lamp read it as $0.00."""
        self.cost("run", "2026-09-04T10:00:00Z", provider="claude", bill=None, role="author", usd=3)
        out = self.run_page("R.lamps = ELS.annunciator.html; open('spend'); R.det = ELS.details.html; R.note = ELS['bills-note'].textContent;")
        self.assertRegex(out["R"]["lamps"], r'data-cell="spend" data-ev="spend" data-view="spend" data-state="ok".*?<b>\$83.00</b>')
        self.assertIn("<dt>No bill</dt><dd>$3.00</dd>", out["R"]["det"])
        self.assertTrue(out["R"]["note"].startswith("Total $83.00 spent: $80.00 marginal, $0.00 subscription list price, "
                                                    "$3.00 on no bill and $0.00 held in 2026-09."), out["R"]["note"])

    def test_the_bills_note_splits_subscription_list_price_from_marginal_spend(self):
        """sd:12595: a plan or subscription bill's dollars are its list price, apart from marginal spend."""
        self.cost("run", "2026-09-04T10:00:00Z", provider="claude", bill="plan", role="author", usd=5)
        out = self.run_page("open('spend'); R.note = ELS['bills-note'].textContent;")
        self.assertTrue(out["R"]["note"].startswith(
            "Total $85.00 spent: $80.00 marginal, $5.00 subscription list price and $0.00 held in 2026-09."),
            out["R"]["note"])

    def test_the_panels_are_four_groups_each_with_at_most_three_lines(self):
        """sd:11196: below Readings, four groups: Spend, Delivery flow, Review quality, Cost and attention. Each
        shows at most three headline lines; every former panel sits in its group, every <details> closed.
        Operator 2026-12-24: the rail lists the groups by name, and Spend still opens first."""
        views = re.search(r"window\.PAGE_VIEWS = (\[.*?\]);", METRICS_JS, re.S).group(1)
        self.assertEqual(re.findall(r"id: '([a-z]+)', label: '([^']+)'", views),
                         [("cost", "Cost and attention"), ("flow", "Delivery flow"), ("review", "Review quality"),
                          ("spend", "Spend")])
        self.assertEqual(re.findall(r"id: '([a-z]+)', label: '[^']+', first: true", views), ["spend"])
        page = (PLUGIN / "metrics.html").read_text(encoding="utf-8")
        self.assertLess(page.index('id="annunciator"'), page.index('<div id="view-'), "Readings stay at the top")
        groups = {m.group(1): m.group(2)
                  for m in re.finditer(r'<div id="view-([a-z]+)"(.*?)(?=<div id="view-|<section [^>]*id="view-settled"|</main>)', page, re.S)}
        panels = {view: re.findall(r'<section class="panel" id="([a-z-]+)"', body) for view, body in groups.items()}
        self.assertEqual(panels, {"spend": ["spend", "usage", "scorecard", "week"],
                                  "flow": ["phases", "times", "lane-runs", "ci", "prs", "age"],
                                  "review": ["reviews"], "cost": ["cost"]})
        for view, body in groups.items():
            self.assertLessEqual(len(re.findall(r'<p class="headline"', body)), 3, view)
            self.assertNotRegex(body, r"<details[^>]*\bopen\b", view)
            for chart in re.findall(r'<(?:table|figure|ol|ul)\b[^>]*\bid="([a-z-]+)"', body):
                before = body[:body.index(f'id="{chart}"')]
                self.assertGreater(before.count("<details"), before.count("</details>"),
                                   f"{view}: #{chart} is not under a closed <details>")

    def test_spend_and_flow_lead_with_their_headline_lines(self):
        """sd:11196: Spend and Delivery flow each read three lines from the parts their details hold."""
        doc = self.doc()
        out = self.run_page("R.lines = ['spend-line', 'sc-line', 'week-line', 'ph-line', 'lane-line', 'pr-line']"
                            ".map(id => ELS[id].textContent);", doc)
        spend, providers, week, phases, lanes, prs = out["R"]["lines"]
        self.assertTrue(spend.startswith("$80.00 spent in 2026-09 on 2 bills"), spend)
        self.assertIn("claude 80% of its 7-day window used", spend)
        self.assertRegex(providers, r"^2 providers: \d+ passes?, \d+ skipped")
        self.assertTrue(week.startswith("The week: "), week)
        self.assertTrue(phases, "the phases line says something")
        self.assertIn("no gate run", lanes)
        self.assertRegex(prs, r"open items?, \d+ ready to send")
        doc["usage"] = {"error": "OperationalError: database is locked"}
        out = self.run_page("R.line = ELS['spend-line'].textContent;", doc)
        self.assertEqual(out["R"]["line"], "Spend not read: OperationalError: database is locked")

    def test_by_model_draws_each_model_and_names_the_unrecorded(self):
        """sd:12593: the panel lists spend per model; a model not recorded says so, and a failed read is unknown."""
        doc = self.doc()
        doc["usage"]["models"] = {"error": "", "month": "2026-09", "rows": [
            {"model": "claude-fixture", "runs": 2, "usd": 2.5, "unpriced": 1},
            {"model": None, "runs": 3, "usd": 1.0, "unpriced": 0}]}
        said = self.run_page("R.m = ELS.model.html;", doc)["R"]["m"]
        self.assertIn("claude-fixture", said)
        self.assertIn("not recorded", said)
        self.assertIn("$2.50 + 1 unknown", said)
        self.assertIn("1 run with no cost", said)  # unknown says why (the design source)
        doc["usage"]["models"]["rows"].append({"model": "claude-a + claude-b", "runs": 1, "usd": 3.0, "unpriced": 0,
                                               "mixed": True})
        said = self.run_page("R.m = ELS.model.html;", doc)["R"]["m"]
        self.assertIn("claude-a + claude-b", said)
        self.assertIn("mixed run, not split", said)
        doc["usage"]["models"] = {"error": "OperationalError: no such column: model"}
        said = self.run_page("R.m = ELS.model.html;", doc)["R"]["m"]
        self.assertIn("no such column: model", said)
        # Review of build/sd-3963: the panel is part of the month's read, so a month not read is its reason too.
        doc["usage"] = {"error": "OperationalError: database is locked"}
        said = self.run_page("R.m = ELS.model.html;", doc)["R"]["m"]
        self.assertIn("<b>▨ Not read.</b> OperationalError: database is locked", said)

    def test_by_model_draws_the_kept_months_rows_not_a_later_run(self):
        """Review of build/sd-3963: the page drew By model from a live read beside the kept month's total, so a
        run that landed after the snapshot was in the panel and not in the total. From the rows to the page."""
        self.cost("run", "2026-09-04T10:00:00Z", provider="claude", bill="plan", role="author", usd=2.5,
                  model="claude-fixture")
        kept = {name: metrics_screen.slow(self.connection, name, now=NOW) for name in metrics_screen.SLOW}
        self.cost("run", "2026-09-05T10:00:00Z", provider="claude", bill="plan", role="author", usd=4,
                  model="claude-fixture")  # a run the kept month has not read
        doc = metrics_screen.document(self.connection, now=NOW, kept=kept.__getitem__)
        out = self.run_page("R.m = ELS.model.html; R.note = ELS['bills-note'].textContent;", doc)["R"]
        drawn = re.search(r'<td class="what">claude-fixture</td><td class="num">(\d+)</td>\s*<td class="num">([^<]*)</td>',
                          out["m"])
        assert drawn is not None, out["m"]
        self.assertEqual(drawn.groups(), ("1", "$2.50"))
        self.assertTrue(out["note"].startswith("Total $82.50 spent"), out["note"])

    def plugins(self, *rows, **document):
        names = ("plugin", "runs", "unknown", "spent", "budget", "state")
        said = {"error": "", "month": "2026-09", "rows": [dict(zip(names, row, strict=True)) for row in rows], **document}
        return self.run_page("R.p = ELS.plugins.html;", {**self.doc(), "plugins": said})["R"]["p"]

    def test_plugins_this_month_shows_each_ones_spend_beside_its_budget(self):
        """sd:15847: over its budget, with none, with one and no run, and with a run of unknown cost."""
        drawn = self.plugins(("hoa", 2, 0, 10.5, 10.0, "budget spent until 2026-10-01"), ("lab", 0, 0, 0.0, 3.0, "open"),
                             ("mail", 2, 1, 1.25, None, "no budget"))
        rows = [re.findall(r"<td[^>]*>(.*?)</td>", row, re.S) for row in re.findall(r"<tr>(<td.*?)</tr>", drawn, re.S)]
        # The state sits under the name, so a phone shows it without scrolling the table.
        self.assertEqual(rows, [["hoa<small>▲ budget spent until 2026-10-01</small>", "2", "$10.50", "$10.00"],
                                ["lab<small>open, no run recorded</small>", "0", "—", "$3.00"],
                                ["mail<small>no budget</small>", "2", "$1.25 + 1 unknown", "—"]])
        self.assertIn('href="/settings#f-dashboard.plugin_budgets"', drawn)

    def test_plugins_this_month_with_nothing_to_show_says_so_and_a_failed_read_is_unknown(self):
        drawn = self.plugins()
        self.assertIn("No plugin run is recorded in 2026-09, and no budget is set.", drawn)
        self.assertIn('href="/settings#f-dashboard.plugin_budgets"', drawn)
        failed = self.plugins(error="ValueError: line 1 <b>")
        self.assertIn("▨ Not read.</b> ValueError: line 1 &lt;b&gt;", failed)
        self.assertIn('href="/settings#f-dashboard.plugin_budgets"', failed, "the row that does not parse is edited there")

    def test_by_model_says_unknown_for_runs_with_no_price_never_zero(self):
        """Lane review of sd:12593: a model whose runs all lack a price read $0.00, as a measured zero does. From
        the cost rows to the cell: unknown, a measured zero and a part-priced sum each read differently."""
        for model, usd in (("claude-unpriced", None), ("claude-unpriced", None), ("claude-free", 0),
                           ("claude-part", 2.5), ("claude-part", None)):
            self.cost("run", "2026-09-04T10:00:00Z", provider="claude", bill="plan", role="author", usd=usd,
                      model=model)
        said = self.run_page("R.m = ELS.model.html;", self.doc())["R"]["m"]
        spent = dict(re.findall(r'<td class="what">(claude-\w+)</td><td class="num">\d+</td>\s*<td class="num">(.*?)</td></tr>',
                                said))
        self.assertEqual(spent, {"claude-unpriced": "2 unknown<small>2 runs with no cost</small>",
                                 "claude-free": "$0.00",
                                 "claude-part": "$2.50 + 1 unknown<small>1 run with no cost</small>"})

    def test_flow_lines_name_unread_lanes_and_prs_never_empty(self):
        """sd:11196 lane finding: a lane or PR not read is named, not 'none'."""
        doc = self.doc()
        doc["lanes"] = {"lanes": [{"repo": "alpha", "path": "/x/alpha",
                                   "times": {"error": "OSError: no journal"}}]}
        doc["prs"] = {"items": 0, "open": 0, "on_you": 0, "on_reviewers": 0, "on_checks": 0,
                      "repos": [], "unknown": ["example/alpha#3: no author"]}
        out = self.run_page("R.l = ELS['lane-line'].textContent; R.p = ELS['pr-line'].textContent;", doc)
        lanes, prs = out["R"]["l"], out["R"]["p"]
        self.assertNotIn("no lane entry", lanes)
        self.assertIn("1 lane not read", lanes)
        self.assertNotIn("No pull request of yours", prs)
        self.assertIn("1 pull request not known whether yours", prs)

    def test_phase_colours_are_scoped_to_an_ancestor_of_the_phase_charts(self):
        """sd:11731 lead review: the panel moved out of `#view-phases`, so its fills lost their colour variables."""
        from html.parser import HTMLParser

        css = (PLUGIN / "static" / "metrics.css").read_text(encoding="utf-8")
        scopes = re.findall(r"([^{}]+)\{[^{}]*--ph-queue\s*:", css)
        self.assertTrue(scopes, "a rule defines --ph-queue")
        ids = {m for scope in scopes for m in re.findall(r"#([\w-]+)", scope)}
        void = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}

        class Ancestors(HTMLParser):
            def __init__(self):
                super().__init__()
                self.stack, self.found = [], {}

            def handle_starttag(self, tag, attrs):
                at = dict(attrs).get("id")
                if at in ("ph-summary", "ph-chart"):
                    self.found[at] = list(self.stack)
                if tag not in void:
                    self.stack.append(at)

            def handle_startendtag(self, tag, attrs):
                pass

            def handle_endtag(self, tag):
                if tag not in void and self.stack:
                    self.stack.pop()

        parser = Ancestors()
        parser.feed((PLUGIN / "metrics.html").read_text(encoding="utf-8"))
        for chart in ("ph-summary", "ph-chart"):
            self.assertIn(chart, parser.found)
            self.assertTrue(ids & set(parser.found[chart]),
                            f"#{chart} has no ancestor among {sorted(ids)}, where the --ph-* colours are set")

    def test_ci_line_names_unread_lane_entries_never_no_gate_run(self):
        """sd:11731 lane review: an unread CI record is named on the line, never folded into 'no gate run'."""
        doc = self.doc()
        doc["ci"] = {"error": "", "days": 7, "since": "2026-09-01T00:00:00Z", "unreadable": 1, "repos": []}
        out = self.run_page("R.l = ELS['lane-line'].textContent;", doc)
        self.assertNotIn("no gate run", out["R"]["l"])
        self.assertIn("1 lane entry not read", out["R"]["l"])
        doc["ci"]["repos"] = [{"repository": "alpha", "passed": 1, "gate": 1}]
        doc["ci"]["unreadable"] = 2
        out = self.run_page("R.l = ELS['lane-line'].textContent;", doc)
        self.assertIn("50% of 2 gate runs passed", out["R"]["l"])
        self.assertIn("2 lane entries not read", out["R"]["l"])

    def test_a_lamp_shows_the_view_that_holds_its_reading(self):
        out = self.run_page("""const lamp = (cell, ev, view) => ({ dataset: { cell, ev, view } });
for (const el of [lamp('ci', 'ci', 'ci'), lamp('spend', '', 'spend')])
  DOC_LISTENERS.click.forEach(f => f({ target: { closest: s => s === '[data-ev]' ? el : null } }));""")
        self.assertEqual(out["shown"], ["ci", "spend"], "a spend lamp that did not read still shows its view")

    def test_the_panels_draw_the_readings_and_name_what_is_not_read(self):
        out = self.run_page("""R.bills = ELS.bills.html; R.trends = ELS.trends.html; R.model = ELS.model.html;
R.sc = ELS['sc-body'].html; R.hist = ELS.hist.html;""")
        r = out["R"]
        self.assertRegex(r["bills"], r'data-ev="bill:capped".*?<rect class="fill caution" width="80.0".*?<span class="g-caution" aria-hidden="true">▲</span>\$80.00')
        self.assertRegex(r["bills"], r'data-ev="bill:plan".*?class="track hatch".*?▨ window')
        self.assertEqual(re.findall(r'data-ev="(t:[^"]+)"', r["trends"]), ["t:claude:2026-09-03", "t:kimi:2026-09-02"])
        self.assertIn("not recorded", r["model"])  # the fixture's run rows name no model (sd:12593)
        self.assertEqual(re.findall(r'data-ev="sc:([^"]+)"', r["sc"]), ["claude", "kimi"])
        self.assertIn('aria-label="3-6d: 1 items, 1 ready to send"', r["hist"])
        # sd:5474: a bar links to Tasks' list at its bucket, open items only, under Realm All (sd:5753): the scope the bar counts.
        self.assertIn('<a class="hbar" href="/tasks?view=list&age=3&active=1&realm=all" aria-label="3-6d', r["hist"])

    def test_observed_activity_names_passes_attempts_and_items_in_both_places(self):
        """sd:16702: the line under The week and its Details show the same counts, each under its own name."""
        doc = self.doc()
        doc["observed"].update(recorded_requests=3, lead_review_passes=724, lane_review_passes=1, finished_review_attempts=0,
                               delivered_items=480, shipped_items=2)
        out = self.run_page("""R.line = ELS.observed.html;
DOC_LISTENERS.click.forEach(f => f({ target: { closest: s => s === '[data-ev]' ? { dataset: { ev: 'observed' } } : null } }));
await flush(); R.details = Object.values(ELS).map(e => e.html || '').join(' ');""", doc)
        self.assertIn("3 requests recorded, 724 lead review passes, 1 lane review pass, 480 items delivered.", out["R"]["line"])
        for name, value in (("Lead review passes", 724), ("Lane review passes", 1), ("Reviewer builds ended", 0),
                            ("Items with delivered code", 480), ("Items with a ship date", 2)):
            self.assertRegex(out["R"]["details"], rf"{name}</dt>\s*<dd[^>]*>{value}</dd>")

    def lane(self):
        c, h = self.connection, "1" * 40
        lane_run(c, "f1", "failed", "2026-09-04T10:00:00Z", expected=h, reason=GATE, item=9)
        lane_run(c, "f2", "merged", "2026-09-04T14:00:00Z", head=h, item=9)
        lane_run(c, "f3", "failed", "2026-09-05T10:00:00Z", reason=REVIEW, item=8)
        lane_run(c, "b1", "merged", "2026-09-05T09:00:00Z", repository="example/beta", head="f" * 40, item=7)

    def test_ci_health_draws_each_repositorys_gate_runs(self):
        """sd:5473: the lane's gate runs per repository; a flaky head lights no Metrics lamp (pack sd:7663)."""
        self.lane()
        doc = self.doc()
        self.assertEqual(doc["attention"], {"state": "caution", "n": 1, "what": "readings past a threshold"})
        out = self.run_page("""R.ci = ELS['ci-body'].html; R.lamps = ELS.annunciator.html;""", doc)
        r = out["R"]
        self.assertEqual(re.findall(r'<tr data-ev="([^"]+)"', r["ci"]), ["ci:example/alpha", "ci:example/beta"])
        alpha = re.search(r'<tr data-ev="ci:example/alpha".*?</tr>', r["ci"]).group(0)
        self.assertEqual(re.findall(r'<td class="num[^"]*">(.*?)</td>', alpha), ["1", "1", "50%", "1"])
        self.assertIn("<td class=\"mono hide-sm\">sd:8 · review</td>", alpha)
        self.assertRegex(r["ci"], r'data-ev="ci:example/alpha"[^>]*><td class="g g-ok">')
        self.assertRegex(r["ci"], r'data-ev="ci:example/beta".*?<td class="num">100%</td>')
        self.assertRegex(r["lamps"], r'data-cell="ci" data-ev="ci" data-view="flow" data-state="ok".*?<b>67%</b> passed.*?3 gate runs<')

    def test_an_empty_range_says_no_run_ended_and_its_lamp_is_unknown(self):
        out = self.run_page("R.ci = ELS['ci-body'].html; R.lamps = ELS.annunciator.html;")
        r = out["R"]
        self.assertIn("No lane entry ended in the last 7 days.", r["ci"])
        self.assertRegex(r["lamps"], r'data-cell="ci" data-ev="ci" data-view="flow" data-state="unknown".*?no gate run')

    def test_a_ci_read_that_failed_is_unknown_with_its_reason_and_no_zeros(self):
        self.lane()
        doc = self.doc()
        doc["ci"] = {"error": "OperationalError: database is locked"}
        out = self.run_page("R.state = ELS['ci-state'].html; R.ci = ELS['ci-body'].html; R.lamps = ELS.annunciator.html;", doc)
        r = out["R"]
        self.assertIn("<b>▨ Not read.</b> OperationalError: database is locked", r["state"])
        self.assertNotIn("data-ev", r["ci"])
        self.assertNotIn("No lane entry", r["ci"])
        self.assertRegex(r["lamps"], r'data-cell="ci" data-ev="ci" data-view="flow" data-state="unknown".*?not read')
        self.assertIn("ci: OperationalError: database is locked", out["states"][-1]["text"])

    def test_the_phases_chart_draws_one_bar_per_bundle_and_the_median_and_skips_a_missing_segment(self):
        """sd:11155: a bundle with a missing edge draws no segment for it, never a zero-width or invented one."""
        doc = self.doc()

        def row(lead, **phases):
            return {"lead": lead, "items": [{"item": lead, "title": f"Item {lead}"}], "repo": "example",
                    "landed": NOW, "gated": 60.0, "total": 600.0, "prepares": 1,
                    "rounds": {"runs": 1, "blocking": 2, "clean": 1, "lane": 0},
                    "phases": {"queue": 60.0, "build": 60.0, "review": 240.0, "wait": 60.0,
                               "prepare": 120.0, "post": 60.0, **phases}}
        doc["phases"] = {"error": "", "window": "today", "since": NOW, "unbuilt": 0, "rows": [row(7), row(8, build=None)],
                         "median": {"queue": 60.0, "build": 60.0, "review": 240.0, "wait": 60.0, "prepare": 120.0, "post": 60.0},
                         "median_gated": 60.0, "median_total": 600.0, "gated_share": 0.1,
                         "share": {"queue": 0.1, "build": 0.05, "review": 0.45, "wait": 0.1, "prepare": 0.2, "post": 0.1}}
        out = self.run_page("R.chart = ELS['ph-chart'].html; R.body = ELS['ph-body'].html; R.sum = ELS['ph-summary'].html;", doc)
        chart = out["R"]["chart"]
        bars = re.findall(r"<li[^>]*>.*?</li>", chart, re.S)
        self.assertEqual(len(bars), 3)
        self.assertIn('class="ph-median"', bars[0])
        self.assertEqual([re.search(r'data-lead="(\d+)"', bar).group(1) for bar in bars[1:]], ["7", "8"])

        def kinds(bar):
            return re.findall(r'<rect class="ph-([a-z]+)"', bar)
        self.assertEqual(kinds(bars[1]), ["queue", "build", "gated", "review", "wait", "prepare", "post"])
        self.assertEqual(kinds(bars[2]), ["queue", "gated", "review", "wait", "prepare", "post"])
        self.assertNotIn('width="0.00"', chart)
        self.assertIn('href="/items/7"', bars[1])
        self.assertIn("Review and fix: review-only rounds · 3.0 min · 1 build run, 2 blocking, 1 clean, 0 lane", bars[1])
        self.assertIn("Review and fix: full-gate lane rounds · 1.0 min", bars[1])  # whole rounds, not gate time
        self.assertNotIn("gate failures", chart + out["R"]["sum"])
        self.assertRegex(out["R"]["body"], r'sd:8</a>.*?<td class="num">1\.0 min</td><td class="num">-</td>')
        self.assertIn("<b>10 min</b> median end to end", out["R"]["sum"])

    def test_a_phases_read_that_failed_is_unknown_with_its_reason(self):
        doc = self.doc()
        doc["phases"] = {"error": "OperationalError: database is locked"}
        out = self.run_page("R.sum = ELS['ph-summary'].html; R.chart = ELS['ph-chart'].html;", doc)
        self.assertIn("<b>▨ Not read.</b> OperationalError: database is locked", out["R"]["sum"])
        self.assertEqual(out["R"]["chart"], "")
        self.assertIn("phases: OperationalError: database is locked", out["states"][-1]["text"])

    def test_unreadable_lane_entries_are_named_not_hidden(self):
        doc = self.doc()
        doc["ci"]["unreadable"] = 2
        out = self.run_page("R.state = ELS['ci-state'].html;", doc)
        self.assertIn("2 lane entries are not readable and are not counted", out["R"]["state"])

    def test_without_a_registry_cap_and_configure_are_off_with_the_reason(self):
        (self.path.parent / "providers.yaml").unlink()
        out = self.run_page("""R.cap = cmd('bill.cap').when(OBJ.get('bill:capped')); R.cf = cmd('providers.configure').when(OBJ.get('sc:kimi'));
C.run(cmd('bill.cap'), OBJ.get('bill:capped')); await flush();""")
        self.assertTrue(out["R"]["cap"].startswith("the provider registry was not read: RegistryError: no provider registry at "))
        self.assertEqual(out["R"]["cf"], out["R"]["cap"])
        self.assertEqual(out["posts"], [])
        self.assertIn("controls: RegistryError", out["states"][-1]["text"])

    # Pack sd:7233: Lane times, Queue's Last 7 days moved here (pack sd:6006).
    TIMES = {"error": "", "lanes": [
        {"repo": "system", "path": "/repos/system", "times": {"days": 7, "entries": 4, "wait": 4500.0, "gate": 610.0,
                                                              "over": True, "slowest": {"item": 42, "title": "A slow one", "total": 9000.0}}},
        {"repo": "quiet", "path": "/repos/quiet", "times": {"days": 7, "entries": 0, "wait": None, "gate": None, "over": False,
                                                            "slowest": None}},
        {"repo": "locked", "path": "/repos/locked", "times": {"error": "the lane times were not read: database is locked"}}]}

    def test_lane_times_shows_each_lanes_medians_and_slowest_entry_and_folds_the_quiet_ones(self):
        """Pack sd:7233: one row per lane with an entry in 7 days; a median wait past an hour is ▲ caution and says the
        question files; a lane with no entry folds into the note; a selected row shows its facts and CLI line."""
        doc = self.doc()
        doc["lanes"] = self.TIMES
        out = self.run_page("R.body = ELS['times-body'].html; R.note = ELS['times-note'].textContent;"
                            " open('lane:/repos/system'); R.det = ELS.details.html;", doc)
        body = out["R"]["body"]
        self.assertEqual(re.findall(r'<tr data-ev="([^"]+)"', body), ["lane:/repos/system", "lane:/repos/locked"])
        system = re.search(r'<tr data-ev="lane:/repos/system".*?</tr>', body).group(0)
        self.assertIn('<td class="g g-caution">▲<span class="sr">caution: median wait past 1 h</span></td>', system)
        self.assertEqual(re.findall(r'<td class="num">(.*?)</td>', system), ["4", "1h 15m", "10m 10s"])
        self.assertIn("sd:42 A slow one · 2h 30m", system)
        self.assertIn('<td class="g g-unknown">▨<span class="sr">not read</span></td>', body)
        self.assertIn("▨ not read: the lane times were not read: database is locked", body)
        self.assertEqual(out["R"]["note"], "▲ Median wait past 1 h: system. The lane run files the parallel-lanes question."
                                           " No entry in 7 days: 1 lane.")
        self.assertIn("sd-ship -C /repos/system lane list", out["R"]["det"])
        self.assertIn("Median wait past 1 h: the lane run files the parallel-lanes question.", out["R"]["det"])

    def test_lane_times_with_no_entry_says_so_and_a_failed_read_is_unknown(self):
        doc = self.doc()
        doc["lanes"] = {"error": "", "lanes": [self.TIMES["lanes"][1]]}
        quiet = self.run_page("R.body = ELS['times-body'].html;", doc)["R"]["body"]
        self.assertIn("No lane ran an entry in the last 7 days.", quiet)
        doc["lanes"] = {"error": "OperationalError: database is locked"}
        out = self.run_page("R.body = ELS['times-body'].html;", doc)
        self.assertIn("<b>▨ Not read.</b> OperationalError: database is locked", out["R"]["body"])
        self.assertIn("lanes: OperationalError: database is locked", out["states"][-1]["text"])

    PRS = {"error": "", "items": 3, "open": 1, "on_you": 9000, "on_reviewers": 4200, "on_checks": 1200, "merged": 1, "to_merge": 5400,
           "unknown": [], "repos": [
               {"repo": "example/system", "items": 2, "open": 1, "on_you": 9000, "on_reviewers": 3600, "merged": 1,
                "to_merge": 5400, "prs": [
                    {"item": 2, "title": "Waiting", "url": "https://github.com/example/system/pull/2", "open": True,
                     "on": "you", "on_you": 7200, "on_reviewers": 0, "to_merge": None},
                    {"item": 1, "title": "Landed", "url": "https://github.com/example/system/pull/1", "open": False,
                     "on": None, "on_you": 1800, "on_reviewers": 3600, "to_merge": 5400}]},
               {"repo": "example/other", "items": 1, "open": 0, "on_you": 0, "on_reviewers": 600, "merged": 0,
                "to_merge": None, "prs": [
                    {"item": 3, "title": "Closed", "url": "https://github.com/example/other/pull/3", "open": False,
                     "on": None, "on_you": 0, "on_reviewers": 600, "to_merge": None}]}]}
    OPEN_SYSTEM = """{ const tr = { dataset: { repo: 'example/system' } };
DOC_LISTENERS.click.forEach(f => f({ target: { closest: s => s === '#prs-body tr.repo' ? tr : null } })); }
await flush();"""

    def test_pr_waits_shows_the_totals_then_one_closed_row_per_repo(self):
        """pack sd:7859, sd:8084: the totals row, then each repository's row with its own totals, closed by default."""
        doc = self.doc()
        doc["prs"] = self.PRS
        out = self.run_page("R.body = ELS['prs-body'].html; R.note = ELS['prs-note'].textContent;", doc)
        rows = re.findall(r"<tr[^>]*>(.*?)</tr>", out["R"]["body"], re.S)
        self.assertEqual(len(rows), 3, "a closed repository shows no pull request rows")
        self.assertIn("All 3 items", rows[0])
        self.assertEqual(re.findall(r'<td class="num[^"]*">(.*?)</td>', rows[0]), ["2h 30m", "1h 10m", "median 1h 30m"])
        self.assertIn('<td class="g g-caution">▲<span class="sr">open on you</span></td>', rows[1])
        self.assertIn('class="disc" data-open="example/system" aria-expanded="false" aria-label="Open example/system"',
                      rows[1])
        self.assertIn("2 pull requests, 1 open", rows[1])
        self.assertEqual(re.findall(r'<td class="num[^"]*">(.*?)</td>', rows[1]), ["2h 30m", "1h 0m", "median 1h 30m"])
        self.assertIn('data-open="example/other"', rows[2])
        self.assertEqual(re.findall(r'<td class="num[^"]*">(.*?)</td>', rows[2]), ["0m 0s", "10m 0s", "none merged"])
        self.assertEqual(out["R"]["note"], "1 pull request open now; waiting in all: 4h 0m, 20m 0s of it on required checks.")

    def test_review_rounds_lists_each_item_with_its_rounds_and_cost(self):
        """sd:10401: one row per item, its title escaped; a cut list says how many it leaves out."""
        doc = self.doc()
        doc["reviews"] = {"error": "", "total": 3, "items": [
            {"item": 7, "title": "Built <b>", "status": "done", "repo": "system", "runs": 1, "blocking": 2,
             "clean": 1, "lane": 2, "rounds": 5, "tokens_in": 1200, "tokens_out": 30, "usd": 3.5,
             "finished": "2026-09-05"},
            {"item": 8, "title": "Open", "status": "ready", "repo": "system", "runs": 1, "blocking": 0,
             "clean": 0, "lane": 0, "rounds": 0, "tokens_in": 0, "tokens_out": 0, "usd": 0, "finished": None}]}
        out = self.run_page("R.body = ELS['rev-body'].html; R.note = ELS['rev-note'].textContent;", doc)
        self.assertIn("sd:7 Built &lt;b&gt;", out["R"]["body"])
        # sd:11187: a Finished cell after Status; an open item reads -, sorted last as an empty value.
        self.assertIn('<td class="hide-sm">done</td><td class="hide-sm">2026-09-05</td>', out["R"]["body"])
        self.assertIn('<td class="hide-sm">ready</td><td class="hide-sm" data-sort-value="">-</td>',
                      out["R"]["body"])
        self.assertIn('<th scope="col" class="hide-sm">Status</th><th scope="col" class="hide-sm">Finished</th>',
                      (PLUGIN / "metrics.html").read_text(encoding="utf-8"))
        self.assertEqual(re.findall(r'<td class="num[^"]*">(.*?)</td>', out["R"]["body"])[:7],
                         ["5", "2", "1", "2", "1,200", "30", "$3.50"])
        self.assertEqual(out["R"]["note"], "The 2 costliest of 3 items.")

    def test_the_review_headline_reads_the_servers_totals_not_the_listed_rows(self):
        """Lead review of build/sd-2459: 200 listed of 201 read 200 rounds and $200; the headline is the totals sent."""
        doc = self.doc()
        doc["reviews"] = {"error": "", "total": 201, "rounds": 201, "usd": 201.0, "items": [
            {"item": n, "title": "Built", "status": "done", "repo": "system", "runs": 1, "blocking": 1, "clean": 0,
             "lane": 0, "rounds": 1, "tokens_in": 1, "tokens_out": 1, "usd": 1.0} for n in range(1, 201)]}
        out = self.run_page("R.line = ELS['rev-line'].textContent;", doc)
        self.assertEqual(out["R"]["line"], "201 review rounds across 201 items, $201.00.")
        # sd:16709: a run or pass with no price is named in the headline and in its row.
        doc["reviews"].update(unpriced=3, items=[{**doc["reviews"]["items"][0], "usd": None, "unpriced": 2},
                                                 {**doc["reviews"]["items"][1], "unpriced": 1}])
        out = self.run_page("R.line = ELS['rev-line'].textContent; R.body = ELS['rev-body'].html;", doc)["R"]
        self.assertEqual(out["line"], "201 review rounds across 201 items, $201.00 + 3 unknown.")
        self.assertEqual(re.findall(r'<td class="num">([^<]*(?:unknown|[$])[^<]*)</td>', out["body"]), ["2 unknown", "$1.00 + 1 unknown"])

    def card(self, panel):
        page = (PLUGIN / "metrics.html").read_text(encoding="utf-8")
        return re.search(rf'<section class="panel" id="{panel}".*?</section>', page, re.S).group(0)

    def test_review_quality_shows_the_fix_rate_line_with_its_tables_closed(self):
        """sd:11191: one headline line per metric; each table sits in a <details> closed by default."""
        doc = self.doc()
        doc["fixes"] = {"error": "", "days": 30, "within": 7, "landed": 4, "fixed": 1, "share": 0.25,
                        "repos": [{"repo": "fixed <b>", "landed": 4, "fixed": 1, "share": 0.25}],
                        "weeks": [{"week": "2026-08-24", "landed": 4, "fixed": 1, "share": 0.25}]}
        out = self.run_page("R.line = ELS['fix-line'].textContent; R.body = ELS['fix-body'].html;", doc)
        self.assertEqual(out["R"]["line"], "25% of 4 items landed in 30 days fixed within 7 days of merge.")
        self.assertIn("fixed &lt;b&gt;", out["R"]["body"])
        self.assertIn("week of 2026-08-24", out["R"]["body"])
        card = self.card("reviews")
        self.assertEqual(re.findall(r'<p class="headline" id="([a-z-]+)"', card),
                         ["rev-line", "fix-line", "acc-line"])
        self.assertEqual(re.findall(r"<details[^>]*>", card), ['<details class="more">'] * 4)

    def test_fix_rounds_per_repo_lists_each_repo_and_says_which_are_left_out(self):
        """sd:16535: one row per repo, its name escaped; the note counts the repos with too few builds."""
        doc = self.doc()
        doc["rounds"] = {"error": "", "last": 10, "least": 5, "few": 2,
                         "repos": [{"repo": "hard <b>", "builds": 10, "fixed": 7, "mean": 3.25}]}
        script = "R.body = ELS['rounds-body'].html; R.note = ELS['rounds-note'].textContent;"
        out = self.run_page(script, doc)["R"]
        self.assertIn("hard &lt;b&gt;", out["body"])
        self.assertEqual(re.findall(r'<td class="num">(.*?)</td>', out["body"]), ["10", "7", "3.3"])
        self.assertEqual(out["note"], "The newest 10 reviewed builds of each managed repository. "
                                      "2 repositories with under 5 are not listed.")
        doc["rounds"] = {"error": "", "last": 10, "least": 5, "few": 0, "repos": []}
        self.assertIn("No managed repository has 5 reviewed builds yet.", self.run_page(script, doc)["R"]["body"])
        doc["rounds"] = {"error": "OperationalError: database is locked"}
        self.assertIn("database is locked", self.run_page(script, doc)["R"]["body"])

    def test_an_unread_fix_rate_says_so_on_its_line(self):
        doc = self.doc()
        doc["fixes"] = {"error": "OperationalError: database is locked"}
        out = self.run_page("R.line = ELS['fix-line'].textContent;", doc)
        self.assertEqual(out["R"]["line"], "Fixed after merge not read: OperationalError: database is locked")

    def test_cost_and_attention_shows_the_attention_line_with_its_table_closed(self):
        """sd:11193: the headline line reads the counts; the per-day table sits in a closed <details>."""
        doc = self.doc()
        doc["asks"] = {"error": "", "days": 30, "questions": 2, "answered": 2, "hours": 2.0, "rulings": 2,
                       "reversed": 1, "share": 0.5,
                       "per_day": [{"day": "2026-09-01", "questions": 2, "rulings": 0, "reversed": 0, "hours": 2.0}]}
        out = self.run_page("R.line = ELS['ask-line'].textContent; R.body = ELS['ask-body'].html;", doc)
        self.assertEqual(out["R"]["line"],
                         "2 questions to you in 30 days, answered in a median 2.0 h; 50% of 2 lead rulings reversed.")
        # sd:14378: the median per answerer follows, the kinds with an answer only.
        doc["asks"]["by"] = {"dashboard": {"answered": 1, "hours": 1.0}, "session": {"answered": 0, "hours": None},
                             "agent": {"answered": 1, "hours": 3.0}}
        split = self.run_page("R.line = ELS['ask-line'].textContent;", doc)
        self.assertEqual(split["R"]["line"], "2 questions to you in 30 days, answered in a median 2.0 h "
                                             "(on Decide 1.0 h, by an agent 3.0 h); 50% of 2 lead rulings reversed.")
        self.assertEqual(re.findall(r'<td class="num[^"]*">(.*?)</td>', out["R"]["body"]), ["2", "2.0 h", "0", "0"])
        card = self.card("cost")
        self.assertIn('<p class="headline" id="ask-line">', card)
        self.assertNotRegex(card, r"<details[^>]*\bopen\b")

    def test_cost_and_attention_shows_the_waste_line_with_unknown_spend_named(self):
        """sd:12594: the waste line leads with the dollars and names the runs of unknown cost; the table gives
        each kind, and a repeat round's spend reads unknown, never $0."""
        doc = self.doc()
        doc["waste"] = {"error": "", "days": 30,
                        "builds": {"count": 2, "runs": 3, "unknown": 1, "usd": 3.5},
                        "items": {"count": 1, "runs": 2, "unknown": 2, "usd": None},
                        "fates": {"nothing": {"count": 0, "runs": 0, "unknown": 0, "usd": 0.0},
                                  "unrecorded": {"count": 1, "runs": 1, "unknown": 1, "usd": None},
                                  "elsewhere": {"count": 1, "runs": 2, "unknown": 0, "usd": 3.5}},
                        "total": {"runs": 4, "unknown": 2, "usd": 3.5},
                        "rounds": {"count": 1, "of": 4, "usd": None}, "retries": {"count": 3, "unread": 2}}
        out = self.run_page("R.line = ELS['waste-line'].textContent; R.body = ELS['waste-body'].html;"
                            " R.note = ELS['waste-note'].textContent;", doc)
        self.assertEqual(out["R"]["note"], "2 lane entries named no repository, branch or enqueue time, so they are in no count.")
        self.assertEqual(out["R"]["line"], "$3.50 + 2 unknown spent on 4 runs of cancelled builds and items in 30 days; "
                                           "1 of 4 blocking rounds repeated an earlier blocker; 3 lane retries.")
        rows = re.findall(r'<tr><td class="what">(.*?)</td>(.*?)</tr>', out["R"]["body"])
        self.assertEqual([(kind, re.findall(r'<td class="num[^"]*">(.*?)</td>', cells)) for kind, cells in rows], [
            ("Cancelled builds", ["2", "3", "$3.50 + 1 unknown"]),
            ("of these, an item not delivered", ["0", "0", "$0.00"]),
            ("of these, done with no landed branch on record", ["1", "1", "1 unknown"]),
            ("of these, delivered by another branch", ["1", "2", "$3.50"]),
            ("Items cancelled after spend", ["1", "2", "2 unknown"]),
            ("Blocking rounds that repeated a blocker", ["1 of 4", "—", "unknown"]),
            ("Lane retries", ["3", "—", "—"])])
        card = self.card("cost")
        # sd:11196 keeps a group to three headlines, so the waste line sits beside them, as the shares line does.
        self.assertRegex(card, r'<p class="foot-note" id="waste-line"></p>\s*<details class="more"><summary>')
        self.assertEqual(len(re.findall(r'<p class="headline"', card)), 3)
        self.assertNotRegex(card, r"<details[^>]*\bopen\b")
        doc["waste"] = {**doc["waste"], "total": {"runs": 0, "unknown": 0, "usd": 0.0}, "rounds": {"count": 0, "of": 0, "usd": None},
                        "retries": {"count": 1, "unread": 2}}
        again = self.run_page("R.line = ELS['waste-line'].textContent;", doc)
        self.assertEqual(again["R"]["line"], "No cancelled build or item ran in 30 days; no blocking round; "
                                             "1 lane retry.")

    def test_a_waste_read_that_failed_says_so_and_shows_no_row(self):
        doc = self.doc()
        doc["waste"] = {"error": "database is locked"}
        out = self.run_page("R.line = ELS['waste-line'].textContent; R.body = ELS['waste-body'].html;", doc)
        self.assertEqual((out["R"]["line"], out["R"]["body"]), ("Waste not read: database is locked", ""))

    def test_cost_and_attention_shows_the_cost_line_first_with_its_tables_closed(self):
        """sd:11192: the median and p90 per pull request lead the card; review reads as not recorded."""
        doc = self.doc()
        phases = {"build": 6.0, "review": None, "fix": 3.0, "lane": 2.0}
        doc["costs"] = {"error": "", "days": 30,
                        "all": {"prs": 2, "median": 5.5, "p90": 6.0, "usd": 11.0, "tokens_in": 31, "tokens_out": 214,
                                "phases": phases, "medians": phases},
                        "repos": [{"repo": "phased <b>", "prs": 2, "median": 5.5, "p90": 6.0, "usd": 11.0,
                                   "tokens_in": 31, "tokens_out": 214, "phases": phases, "medians": phases}]}
        out = self.run_page("R.line = ELS['cost-line'].textContent; R.body = ELS['cost-body'].html;", doc)
        self.assertEqual(out["R"]["line"], "$5.50 median per pull request, p90 $6.00, over 2 pull requests delivered in 30 days.")
        doc["costs"]["all"]["hand"] = 1
        again = self.run_page("R.line = ELS['cost-line'].textContent;", doc)
        self.assertEqual(again["R"]["line"], "$5.50 median per pull request, p90 $6.00, over 2 pull requests delivered "
                                           "in 30 days (1 hand-built: lane review cost only).")
        # sd:16709: the headline and each phase name the pull requests no whole price covers.
        doc["costs"]["all"].update(hand=0, unpriced={"prs": 1})
        doc["costs"]["repos"][0].update(unpriced={"prs": 1, "build": 0, "review": 0, "fix": 0, "lane": 1})
        part = self.run_page("R.line = ELS['cost-line'].textContent; R.body = ELS['cost-body'].html;", doc)["R"]
        self.assertTrue(part["line"].endswith("delivered in 30 days; 1 of them holds a cost with no price."), part["line"])
        self.assertIn('<td class="num hide-sm">$2.00 + 1 unknown</td>', part["body"])
        self.assertIn("phased &lt;b&gt;", out["R"]["body"])
        self.assertEqual(re.findall(r'<td class="num[^"]*">(.*?)</td>', out["R"]["body"]),
                         ["2", "$5.50", "$6.00", "$6.00", "—", "$3.00", "$2.00", "214"])
        card = self.card("cost")
        # sd:11194 merged in: the area line closes the card.
        self.assertEqual(re.findall(r'<p class="headline" id="([a-z-]+)"', card), ["cost-line", "ask-line", "area-line"])
        # sd:12594 adds the waste table, closed like the three before it.
        self.assertEqual(re.findall(r"<details[^>]*>", card), ['<details class="more">'] * 4)

    def test_the_cost_card_shows_the_area_line_with_its_weeks_closed_under_it(self):
        """sd:11194 (ruling: one headline line, its table in a <details> closed by default)."""
        doc = self.doc()
        week = {area: {"items": 0, "usd": 0.0} for area in metrics_screen.AREAS}
        doc["areas"] = {"error": "", "areas": list(metrics_screen.AREAS), "rule": "the rule", "realms": "read",
                        "realms_problems": [], "weeks": [
                            {"week": "2026-08-24", "areas": week, "unplaced": 0.0},
                            {"week": "2026-08-31", "areas": {**week, "work": {"items": 2, "usd": 6.5},
                                                             "personal": {"items": 1, "usd": 1.25}}, "unplaced": 0.5}]}
        out = self.run_page("R.line = ELS['area-line'].textContent; R.body = ELS['area-body'].html;"
                            " R.note = ELS['area-note'].textContent;", doc)
        self.assertEqual(out["R"]["line"], "Last 2 weeks: work 2 items, $6.50, $3.25 per shipped item"
                                           " · personal 1 item, $1.25, "
                                           "$1.25 per shipped item · research 0 items, $0.00, — per shipped item.")
        self.assertIn('<td class="what">week of 2026-08-31</td><td class="num">2 · $6.50</td>', out["R"]["body"])
        self.assertIn("$0.50 not tied to an item or a repo", out["R"]["note"])
        page = (PLUGIN / "metrics.html").read_text(encoding="utf-8")
        card = re.search(r'<section class="panel" id="cost".*?</section>', page, re.S)
        assert card is not None, "no Cost and attention card"
        self.assertRegex(card.group(0), r'<p class="headline" id="area-line"></p>\s*<details class="more"><summary>')
        self.assertNotRegex(card.group(0), r"<details[^>]*\bopen\b", "every details closed by default")
        doc["areas"] = {"error": "OperationalError: database is locked"}
        out = self.run_page("R.line = ELS['area-line'].textContent;", doc)
        self.assertEqual(out["R"]["line"], "Areas not read: OperationalError: database is locked")

    def area_total(self, **areas) -> dict:
        """The area line and the total row's cells, for one week of `areas` beside an empty one."""
        doc, empty = self.doc(), {area: {"items": 0, "usd": 0.0, "unknown": 0} for area in metrics_screen.AREAS}
        doc["areas"] = {"error": "", "areas": list(metrics_screen.AREAS), "rule": "the rule", "realms": "read",
                        "realms_problems": [], "weeks": [
                            {"week": "2026-08-24", "areas": empty, "unplaced": 0.0},
                            {"week": "2026-08-31", "areas": {**empty, **areas}, "unplaced": 0.0}]}
        out = self.run_page("R.line = ELS['area-line'].textContent; R.body = ELS['area-body'].html;", doc)["R"]
        total = re.search(r'<tr class="total">(.*?)</tr>', out["body"], re.S)
        assert total is not None, "no total row under the weeks"
        return {"line": out["line"], "cells": re.findall(r"<td[^>]*>(.*?)</td>", total.group(1), re.S)}

    def test_an_area_shows_its_spend_per_shipped_item(self):
        """sd:15847: area dollars over the weeks shown / items shipped in them, work that shipped nothing included."""
        out = self.area_total(work={"items": 4, "usd": 20.0, "unknown": 0})
        self.assertIn("work 4 items, $20.00, $5.00 per shipped item", out["line"])
        self.assertEqual(out["cells"][:2], ["area spend per shipped item", "$5.00"])

    def test_an_area_that_shipped_nothing_shows_a_dash_and_keeps_its_dollars(self):
        """sd:15847: never $0 and never a division by zero."""
        out = self.area_total(personal={"items": 0, "usd": 3.0, "unknown": 0})
        self.assertIn("personal 0 items, $3.00, — per shipped item", out["line"])
        self.assertEqual(out["cells"], ["area spend per shipped item", "—", "—", "—"])

    def test_an_area_with_an_unknown_cost_marks_the_figure(self):
        """sd:15847: a partial sum is never shown as the full price, and no known dollar is no figure at all."""
        out = self.area_total(work={"items": 4, "usd": 20.0, "unknown": 2}, personal={"items": 2, "usd": 0.0, "unknown": 1})
        self.assertEqual(out["cells"], ["area spend per shipped item", "$5.00 + 2 unknown", "1 unknown", "—"])

    def test_review_quality_shows_one_line_per_metric_with_every_details_closed(self):
        """sd:11190 layout ruling: the Review quality card leads with one headline line per metric, each
        table in a <details> closed by default; reviewer accuracy shows each reviewer's fixed and rejected."""
        doc = self.doc()
        doc["reviews"] = {"error": "", "total": 1, "rounds": 5, "usd": 3.5, "items": [
            {"item": 7, "title": "Built", "status": "done", "repo": "system", "runs": 1, "blocking": 2,
             "clean": 1, "lane": 2, "rounds": 5, "tokens_in": 1200, "tokens_out": 30, "usd": 3.5}]}
        doc["accuracy"] = {"error": "", "since": "2026-08-07T12:00:00+00:00", "reviewers": [
            {"reviewer": "lane codex", "fixed": 1, "rejected": 0, "filed": 0, "open": 0, "total": 1},
            {"reviewer": "lead claude", "fixed": 0, "rejected": 1, "filed": 0, "open": 0, "total": 1}],
            "total": {"fixed": 1, "rejected": 1, "filed": 0, "open": 0, "total": 2}}
        out = self.run_page("R.lines = [ELS['rev-line'].textContent, ELS['acc-line'].textContent];"
                            "R.acc = ELS['acc-body'].html;", doc)
        self.assertEqual(out["R"]["lines"], ["5 review rounds across 1 item, $3.50.",
                                             "50% of 2 blocking findings fixed, 50% rejected, in 30 days."])
        rows = re.findall(r"<tr>(.*?)</tr>", out["R"]["acc"], re.S)
        self.assertEqual([re.findall(r'<td class="num[^"]*">(.*?)</td>', row)[:4] for row in rows],
                         [["1", "0", "0", "0"], ["0", "1", "0", "0"]])
        self.assertIn("lead claude", rows[1])
        page = (PLUGIN / "metrics.html").read_text(encoding="utf-8")
        card = page.split('<section class="panel" id="reviews"', 1)[1].split("</section>", 1)[0]
        self.assertIn("Review quality", card)
        details = re.findall(r"<details[^>]*>", card)
        self.assertEqual(len(details), 4)
        self.assertTrue(all(" open" not in tag for tag in details), details)
        self.assertLess(card.index('id="rev-line"'), card.index('id="rev-table"'))
        self.assertLess(card.index('id="acc-line"'), card.index('id="acc-table"'))

    def test_a_press_on_a_repo_row_opens_its_pull_requests_slowest_first(self):
        doc = self.doc()
        doc["prs"] = self.PRS
        out = self.run_page(self.OPEN_SYSTEM + "\nR.body = ELS['prs-body'].html;", doc)
        rows = re.findall(r"<tr[^>]*>(.*?)</tr>", out["R"]["body"], re.S)
        self.assertEqual(len(rows), 5)
        self.assertIn('aria-expanded="true" aria-label="Close example/system"', rows[1])
        self.assertIn('<td class="g g-caution">▲<span class="sr">open, on you</span></td>', rows[2])
        self.assertIn('href="https://github.com/example/system/pull/2"', rows[2])
        self.assertEqual(re.findall(r'<td class="num[^"]*">(.*?)</td>', rows[2]), ["2h 0m", "0m 0s", "not merged"])
        self.assertIn('<span class="sr">ended</span>', rows[3])
        self.assertIn('data-open="example/other"', rows[4])
        again = self.run_page(self.OPEN_SYSTEM + "\n" + self.OPEN_SYSTEM + "\nR.body = ELS['prs-body'].html;", doc)
        self.assertEqual(len(re.findall(r"<tr[^>]*>", again["R"]["body"])), 3, "a second press closes it")

    def test_a_pull_request_not_read_is_named_not_counted(self):
        doc = self.doc()
        doc["prs"] = {**self.PRS, "unknown": ["sd:9: no reading of its author and requested reviewers"]}
        note = self.run_page("R.note = ELS['prs-note'].textContent;", doc)["R"]["note"]
        self.assertIn("▨ Not counted, not known whether yours: sd:9: no reading of its author and requested reviewers.",
                      note)

    def test_an_unlinked_pull_request_shows_no_item_and_its_tags(self):
        """sd:8116: no sd: name for a pull request with no item; draft and approx. say what the row is."""
        doc = self.doc()
        system = self.PRS["repos"][0]
        extra = {"item": None, "title": "Unlinked", "url": "https://github.com/example/system/pull/5", "open": True,
                 "on": "you", "on_you": 60, "on_reviewers": 0, "to_merge": None, "approximate": True, "draft": True,
                 "stale": False}
        doc["prs"] = {**self.PRS, "repos": [{**system, "prs": [extra, *system["prs"]]}, *self.PRS["repos"][1:]]}
        out = self.run_page(self.OPEN_SYSTEM + "\nR.body = ELS['prs-body'].html;", doc)
        rows = re.findall(r"<tr[^>]*>(.*?)</tr>", out["R"]["body"], re.S)
        self.assertIn('href="https://github.com/example/system/pull/5" target="_blank" rel="noopener noreferrer">Unlinked</a>'
                      "<small>draft · approx.</small>", rows[2])
        self.assertNotIn("sd:null", out["R"]["body"])

    def test_pr_waits_with_none_says_so_and_a_failed_read_is_unknown(self):
        doc = self.doc()
        doc["prs"] = {**self.PRS, "items": 0, "open": 0, "repos": []}
        self.assertIn("No pull request of yours has a lane note yet.",
                      self.run_page("R.b = ELS['prs-body'].html;", doc)["R"]["b"])
        doc["prs"] = {"error": "OperationalError: database is locked"}
        out = self.run_page("R.b = ELS['prs-body'].html;", doc)
        self.assertIn("<b>▨ Not read.</b> OperationalError: database is locked", out["R"]["b"])
        self.assertIn("prs: OperationalError: database is locked", out["states"][-1]["text"])

    def test_a_part_that_failed_is_a_partial_read_and_its_panel_is_unknown(self):
        doc = self.doc()
        doc["scorecard"] = {"error": "OperationalError: database is locked"}
        out = self.run_page("R.sc = ELS['sc-body'].html; R.bills = ELS.bills.html;", doc)
        self.assertEqual(out["states"][-1]["kind"], "partial")
        self.assertIn("scorecard: OperationalError: database is locked", out["states"][-1]["text"])
        self.assertIn("<b>▨ Not read.</b> OperationalError: database is locked", out["R"]["sc"])
        self.assertIn('data-ev="bill:capped"', out["R"]["bills"])

    def test_every_guarded_part_of_the_document_counts_toward_a_partial_read(self):
        """Review of sd:12593: `models` failed and the page claimed every reading current. Each part the document
        guards on its own is in metrics.js's partial-read list."""
        js = (PLUGIN / "static" / "metrics.js").read_text(encoding="utf-8")
        found = re.search(r"const parts = \[\.\.\.\[([^\]]+)\]", js)
        assert found is not None, "metrics.js names its parts list"
        listed = set(re.findall(r"'(\w+)'", found.group(1)))
        guarded = set(self.doc()) - {"read", "range", "attention", "ranged"}
        self.assertEqual(guarded - listed, set())
        # By model is kept with the month (review of build/sd-3963): its own failed read still counts.
        doc = self.doc()
        doc["usage"]["models"] = {"error": "OperationalError: no such column: model"}
        out = self.run_page("", doc)
        self.assertEqual(out["states"][-1]["kind"], "partial")
        self.assertIn("models: OperationalError: no such column: model", out["states"][-1]["text"])

    def test_a_stale_month_lights_no_lamp_and_the_clock_shows_the_oldest_reading(self):
        doc = self.doc()
        doc["usage"] = dict(doc["usage"], observed="2026-09-06T11:31:00Z", stale="database is locked")
        doc["numbers"] = dict(doc["numbers"], observed="2026-09-06T11:58:00Z")
        doc["attention"] = metrics_screen._attention(doc["usage"], doc["trend"])
        out = self.run_page("R.lamps = ELS.annunciator.html;", doc)
        lamps = out["R"]["lamps"]
        states = dict(re.findall(r'data-cell="([\w-]+)"[^>]*data-state="(\w+)"', lamps))
        self.assertEqual({k: v for k, v in states.items() if k != "ci"}, {"spend": "unknown", "w-claude": "unknown", "bound": "unknown"})
        self.assertEqual(out["states"][-1]["kind"], "partial")
        self.assertIn("usage: stale since 11:31 UTC: database is locked", out["states"][-1]["text"])

    def test_a_document_that_does_not_arrive_leaves_no_reading_and_says_so(self):
        out = self.run_page("""R.before = ELS.annunciator.html;
DOC = { error: 'Open a dashboard page before reading Metrics.' }; STATUS = 403;
window.PAGE_AGAIN.run(); await flush();
R.lamps = ELS.annunciator.html; R.bills = ELS.bills.html;""")
        self.assertEqual(out["gets"], ["/api/metrics", "/api/metrics"])
        self.assertIn("data-cell=", out["R"]["before"])
        self.assertEqual(out["states"][-1]["kind"], "error")
        self.assertNotIn("data-cell=", out["R"]["lamps"])
        self.assertNotIn("data-ev=", out["R"]["bills"])
        self.assertEqual(out["attention"][-1], {"state": "unknown", "n": 0, "what": "Metrics not read"})

    def six(self):
        self.cost("run", "2026-07-15T10:00:00Z", provider="kimi", bill="capped", role="author", usd=5)
        self.cost("run", "2026-07-16T10:00:00Z", provider="claude", bill="plan", role="reviewer", usd=0)
        self.cost("run", "2026-07-17T10:00:00Z", provider="claude", bill=None, role="author", usd=2)
        return metrics_screen.document(self.connection, now=NOW, span="6mo")

    SIX = """var SIX = %s;
ANSWER = path => path === '/api/metrics?range=6mo' ? [200, SIX] : path === '/api/metrics' ? [STATUS, DOC] : [404, { error: 'no answer' }];
OUT.urls = []; window.shell.url = q => OUT.urls.push(q);
const press = range => ELS.range.listeners.change[0]({ target: { type: 'select-one', dataset: { pick: 'range' }, value: range }, currentTarget: { querySelectorAll: () => [...ELS.range.html.matchAll(/<select [^>]*data-pick="(\\w+)"/g)].map(m => ({ dataset: { pick: m[1] }, focus() { R.focus = m[1]; } })) } });
"""

    def test_6mo_is_live_reads_the_six_months_and_keeps_the_choice_in_the_address(self):
        """pack sd:7208: 6mo reads ?range=6mo; Spend draws each month by bill, a month with no rows says so, never $0."""
        out = self.run_page(self.SIX % json.dumps(self.six()) + """R.before = ELS.range.html; R.hidden = ELS['months-block'].hidden;
press('6mo'); await flush();
R.after = ELS.range.html; R.shown = ELS['months-block'].hidden; R.head = ELS['months-head'].html; R.months = ELS['months-body'].html;
R.note = ELS['months-note'].textContent; R.sc = ELS['sc-span'].textContent; R.ci = ELS['ci-body'].html; R.lamps = ELS.annunciator.html;
open('mo:2026-04'); R.empty = ELS.details.html; open('mo:2026-07'); R.july = ELS.details.html;
press('7d'); await flush(); R.back = ELS['months-block'].hidden;""")
        r = out["R"]
        self.assertIn('<label class="label" for="f-range">Range</label><select id="f-range" class="fsel" data-pick="range">', r["before"])
        self.assertEqual(re.findall(r'<option value="(\w+)"( selected)?(?: (disabled) title="[^"]+")?>([^<]+)<', r["before"]),
                         [("24h", "", "disabled", "1 day"), ("7d", " selected", "", "7 days"), ("30d", "", "disabled", "30 days"), ("6mo", "", "", "6 months")])
        self.assertIn('<option value="6mo" selected>6 months</option>', r["after"])
        self.assertEqual(r["focus"], "range", "the redraw replaced the select, so the pick lost the keyboard")
        self.assertEqual(out["gets"], ["/api/metrics", "/api/metrics?range=6mo", "/api/metrics"])
        self.assertEqual(out["urls"], [[["range", "6mo"]], []])
        self.assertEqual((r["hidden"], r["shown"], r["back"]), (True, False, True))
        self.assertEqual(re.findall(r'<th scope="col"[^>]*>([^<]+)</th>', r["head"]), ["Month", "Total", "capped", "plan", "no bill"])
        rows = dict(re.findall(r'<tr data-ev="mo:([\d-]+)".*?>(.*?)</tr>', r["months"]))
        self.assertEqual(list(rows), ["2026-04", "2026-05", "2026-06", "2026-07", "2026-08", "2026-09"])
        for month in ("2026-04", "2026-05", "2026-06", "2026-08"):
            self.assertIn('<td class="why" colspan="4">no rows</td>', rows[month], month)
            self.assertNotIn("$", rows[month], month)
        self.assertEqual(re.findall(r'<td class="num">(.*?)</td>', rows["2026-07"]), ["$7.00", "$5.00", "▨ window", "$2.00"])
        self.assertEqual(re.findall(r'<td class="num">(.*?)</td>', rows["2026-09"]), ["$80.00", "$80.00", "▨ window", "—"])
        self.assertIn("<small>to date</small>", rows["2026-09"])
        self.assertEqual(r["note"], "Total $87.00 over 2026-04 to 2026-09; 4 months with no ledger row. ▨ marks a bill that spends a vendor window, not a zero.")
        self.assertEqual(r["sc"], "2026-04 to 2026-09.")
        self.assertIn("No lane entry ended since 2026-04-01.", r["ci"])
        self.assertIn('data-cell="ci" data-ev="ci" data-view="flow" data-state="unknown"', r["lamps"])
        self.assertIn("<h2>2026-04 · no rows</h2>", r["empty"])
        self.assertIn("<code>sd db usage --month 2026-07</code>", r["july"])
        self.assertIn("<dt>plan</dt><dd>window, not dollars</dd><dt>No bill</dt><dd>$2.00</dd>", r["july"])

    def test_spend_draws_each_capped_bills_burn_its_cap_and_the_projection(self):
        """pack sd:7524: Operations Usage's burn line, ported. 80 by day 6 is 13.33 a day: 400 by day 30, and the
        cap of 100 is passed on day 7.5, so day 8. A plan bill draws its windows and no burn."""
        burns = self.run_page("R.burns = ELS.burns.html;")["R"]["burns"]
        self.assertEqual(re.findall(r'data-burn="([^"]+)"', burns), ["capped"])
        self.assertIn('class="cap" data-cap="100.00"', burns)
        self.assertIn('data-points="2:80.00"', burns)
        self.assertIn('class="proj" data-end="400.00" data-cross="8"', burns)
        self.assertIn("passes its cap on day 8", burns)

    def test_the_projection_meets_the_cap_rule_on_the_day_it_crosses(self):
        """Usage's own case (test_usage_screen, PR #430 review): 40 by day 8 is 5 a day, 100 is passed on day 20, and the
        drawn line stops there on the cap's height; a day earlier the rate is 40/7 and 17.5 is day 18. A past month
        draws no projection."""
        def burns(today, month="2026-09"):
            doc = self.doc()
            doc["usage"].update(today=today, days=30, month=month)
            doc["usage"]["bills"][0].update(burn=[[1, 10.0], [5, 40.0]], cap=100.0, spent=40.0)
            return self.run_page("R.burns = ELS.burns.html;", doc)["R"]["burns"]

        drawn = burns(8)
        self.assertIn('class="proj" data-end="150.00" data-cross="20"', drawn)
        cap = re.search(r'<line class="cap" data-cap="[\d.]+" x1="([\d.]+)" x2="([\d.]+)" y1="([\d.]+)"', drawn)
        line = re.search(r'<line class="proj" data-end="[\d.]+" data-cross="\d+" x1="[\d.]+" y1="[\d.]+" x2="([\d.]+)" y2="([\d.]+)"', drawn)
        self.assertIsNotNone(cap, drawn)
        self.assertIsNotNone(line, drawn)
        left, right = float(cap.group(1)), float(cap.group(2))
        self.assertAlmostEqual(float(line.group(1)), left + (right - left) * 19 / 29, places=1)
        self.assertEqual(line.group(2), cap.group(3))
        self.assertIn('data-end="171.43" data-cross="18"', burns(7))
        self.assertNotIn('class="proj"', burns(None, "2026-08"))

    def test_the_month_picker_reads_that_month_and_keeps_it_in_the_address(self):
        """pack sd:7524: Operations Usage's ?month= picker, on Spend. A past month's lamp is that month, not to date."""
        august = metrics_screen.document(self.connection, now=NOW, month="2026-08")
        out = self.run_page("""var AUG = %s;
ANSWER = path => path === '/api/metrics?month=2026-08' ? [200, AUG] : path === '/api/metrics' ? [STATUS, DOC] : [404, { error: 'no answer' }];
OUT.urls = []; window.shell.url = q => OUT.urls.push(q);
R.before = ELS.month.value; R.head = ELS['bills-h'].textContent;
ELS.month.value = '2026-08'; ELS.month.listeners.change[0]({ target: ELS.month }); await flush();
R.after = ELS['bills-h'].textContent; R.lamps = ELS.annunciator.html;
ELS.month.value = ''; ELS.month.listeners.change[0]({ target: ELS.month }); await flush();""" % json.dumps(august))
        r = out["R"]
        self.assertEqual((r["before"], r["head"], r["after"]), ("2026-09", "Dollars in 2026-09, by bill", "Dollars in 2026-08, by bill"))
        self.assertEqual(out["gets"], ["/api/metrics", "/api/metrics?month=2026-08", "/api/metrics"])
        self.assertEqual(out["urls"], [[["month", "2026-08"]], []])
        self.assertRegex(r["lamps"], r'data-cell="spend".*?<small>2026-08 · 2 bills</small>')
        self.assertNotIn("/operations", METRICS_JS, "Metrics opens no Operations area")

    def test_a_past_month_draws_the_live_windows_and_an_unread_meter_as_unknown(self):
        """Lead review of 960414d82: Budget used, now and the week lamps stay on the live meter for a past month."""
        august = metrics_screen.document(self.connection, now=NOW, month="2026-08")
        r = self.run_page("R.windows = ELS.windows.html; R.lamps = ELS.annunciator.html;", august)["R"]
        self.assertIn("80%", r["windows"])
        self.assertRegex(r["lamps"], r'data-cell="w-claude".*?<b>80%</b> used')
        august["usage"] = {**august["usage"], "meter": [], "meter_error": "OperationalError: database is locked"}
        r = self.run_page("R.windows = ELS.windows.html;", august)["R"]
        self.assertIn("database is locked", r["windows"])
        self.assertNotIn("No current meter reading", r["windows"])

    def test_the_week_names_the_hour_it_starts_and_ends(self):
        """sd:16710: two dates read as eight days; both ends are the read's own hour, seven days apart."""
        out = self.run_page("""const at = iso => new Date(iso).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', timeZoneName: 'short' });
            R.want = `${at('2026-08-30T12:00:00Z')} → ${at('2026-09-06T12:00:00Z')}`;
            R.line = ELS['observed'].html; R.week = ELS['week-body'].html;""")["R"]
        self.assertIn(f"Observed {out['want']}:", out["line"])
        self.assertIn("week 2026-08-30 12:00 to 2026-09-06 12:00 UTC", out["week"])

    def test_a_week_whose_git_histories_were_not_read_shows_no_zero(self):
        """sd:16712: the fixture's one repository has no checkout, so reverts are unknown, and the row says why."""
        week = self.run_page("R.week = ELS['week-body'].html;")["R"]["week"]
        row = re.search(r'<tr data-ev="num:reverts".*?</tr>', week)[0]
        self.assertIn('<td class="g g-unknown">', row)
        self.assertIn('<td class="num">—</td>', row)
        self.assertIn("repositories read 0 of 1 · not read /repos/system</td>", row)

    def test_a_week_number_with_no_rows_is_unknown_not_a_measured_zero(self):
        """Operations Usage's rule (test_controls_actions, retired in pack sd:7524): no cost row is not $0.00."""
        doc = self.doc()
        for row in doc["numbers"]["rows"]:
            row["value"] = None
        week = self.run_page("R.week = ELS['week-body'].html;", doc)["R"]["week"]
        self.assertEqual(len(re.findall(r'<td class="g g-unknown">', week)), len(doc["numbers"]["rows"]))
        self.assertNotIn("$0.00", week)

    def test_while_reading_each_section_shows_loading_and_the_month_reads(self):
        """sd:9318: no chart section sits empty under its head while Metrics reads, and Month is no blank mask."""
        hold = ("var HELD = [], F0 = fetch;\n"
                "fetch = (p, o) => new Promise(done => HELD.push(() => done(F0(p, o))));\n")
        out = self.run_page("""R.loading = OUT.slots; R.month = ELS.month.value; OUT.slots = [];
HELD.forEach(f => f()); await flush(); R.after = OUT.slots; R.read = ELS.month.value;""", before=hold)
        r, sections = out["R"], ["state-bills", "state-windows", "state-burns", "state-trends", "state-model"]
        self.assertEqual(r["loading"], [[s, "loading"] for s in sections])
        self.assertRegex(r["month"] or "", r"^\d{4}-\d{2}$")
        self.assertEqual(r["after"], [[s, None] for s in sections])
        self.assertEqual(r["read"], "2026-09")
        page = (PLUGIN / "metrics.html").read_text(encoding="utf-8")
        for s in sections:
            self.assertIn(f'<div id="{s}" hidden></div>', page)

    def test_the_address_opens_the_page_at_its_month_and_range(self):
        out = self.run_page("", before="location.search = '?range=6mo&month=2026-08';\n")
        self.assertEqual(out["gets"], ["/api/metrics?range=6mo&month=2026-08"])

    def test_the_address_opens_the_page_at_6mo(self):
        out = self.run_page("R.range = ELS.range.html;", before="location.search = '?range=6mo';\n")
        self.assertEqual(out["gets"], ["/api/metrics?range=6mo"])
        self.assertIn('<option value="6mo" selected>', out["R"]["range"])

    def test_a_selected_reading_shows_its_facts_and_cli_line(self):
        out = self.run_page("open('sc:kimi'); R.det = ELS.details.html;")
        self.assertIn("<h2>kimi</h2>", out["R"]["det"])
        self.assertIn("sd providers configure --file CONFIG.json", out["R"]["det"])

    def test_the_page_keeps_the_shells_keys_and_reads_through_the_shared_reader(self):
        self.assertIn("S.read(spec)", METRICS_JS)
        self.assertNotIn("innerHTML", METRICS_JS)
        self.assertNotRegex(METRICS_JS, r"\.style\.")
        self.assertNotRegex(METRICS_JS, r"e\.key !?== '[jk]'")
        self.assertIn("window.PAGE_LIST", METRICS_JS)


WRITE = """
var POSTED = (path, body) => [200, { revision: 'after-' + OUT.posts.length }];
ANSWER = (path, body) => path === '/api/metrics' ? [STATUS, DOC] : POSTED(path, body);
const said = () => (ELS.details.html.match(/data-said="([a-z]+)"[^>]*>(?:<span class="g-unknown" aria-hidden="true">▨<\\/span> )?(.*?)<\\/p>/) || []).slice(1);
"""


class TheControlsScript(Controlled):
    """Cap and Configure in metrics.js: what each posts, and what the page says for each answer."""

    run_page = TheScript.run_page

    def write(self, body, doc=None):
        return self.run_page(WRITE + body, doc)

    def test_cap_posts_the_typed_number_with_the_read_revision_and_undo_posts_the_old_cap(self):
        revision = self.doc()["controls"]["revision"]
        out = self.write("""open('bill:capped'); FIELD_VALUES = { cap: '50' }; C.run(cmd('bill.cap'), OBJ.get('bill:capped')); await flush();
R.said = said(); lastUndo().undo(); await flush();""")
        self.assertEqual(out["posts"][0][:2], ["/api/metrics/cap", {"bill": "capped", "revision": revision, "cap_usd_month": 50}])
        self.assertEqual(out["posts"][1][:2], ["/api/metrics/cap", {"bill": "capped", "revision": "after-1", "cap_usd_month": 100.0}])
        self.assertEqual(out["confirms"], ["bill.cap"])
        self.assertEqual(out["toasts"][:1], [["Cap set to $50.00 · capped bill", True]])
        self.assertEqual(out["toasts"][-1], ["Cap set to $50.00 undone · capped bill", False])
        self.assertEqual(out["R"]["said"], ["landed", "Cap set to $50.00."])

    def test_an_undo_pressed_on_settled_selects_no_bill_there(self):
        """Batch review of sd:15969: the Undo of a cap, pressed after a switch to Settled, put the bill back in Details."""
        out = self.write("""open('bill:capped'); FIELD_VALUES = { cap: '50' }; C.run(cmd('bill.cap'), OBJ.get('bill:capped')); await flush();
window.shell.view.current = () => 'settled'; ELS.details.html = 'theirs'; lastUndo().undo(); await flush(); R.det = ELS.details.html;""")
        self.assertEqual(out["R"]["det"], "theirs")
        self.assertEqual(out["toasts"][-1], ["Cap set to $50.00 undone · capped bill", False])

    def test_none_clears_the_cap_and_a_start_bill_is_off_with_the_reason(self):
        self.doc()  # the first read seeds the `sub` row the cost below names
        self.cost("run", "2026-09-04T10:00:00Z", provider="claude", bill="sub", role="author", usd=1)
        out = self.write("""FIELD_VALUES = { cap: 'none' }; C.run(cmd('bill.cap'), OBJ.get('bill:capped')); await flush();
R.sub = cmd('bill.cap').when(OBJ.get('bill:sub'));""")
        self.assertEqual(out["posts"][0][1]["cap_usd_month"], None)
        self.assertEqual(out["toasts"][0], ["Cap cleared · capped bill", True])
        self.assertEqual(out["R"]["sub"], "a 'start' entry is billed to it, so no cap can be set")

    def test_a_legacy_clear_asks_first_posts_null_and_offers_no_undo(self):
        self.doc()
        self.cost("run", "2026-09-04T10:00:00Z", provider="claude", bill="sub", role="author", usd=1)
        with self.connection:
            self.connection.execute("UPDATE bill SET cap_usd_month = 5.0 WHERE name = 'sub'")
        out = self.write("""R.fields = cmd('bill.cap').fields(OBJ.get('bill:sub')); R.ask = cmd('bill.cap').askFirst;
C.run(cmd('bill.cap'), OBJ.get('bill:sub')); await flush();""")
        self.assertEqual((out["R"]["fields"], out["R"]["ask"]), ([], True))
        self.assertEqual(out["posts"][0][:2], ["/api/metrics/cap", {"bill": "sub", "revision": self.doc()["controls"]["revision"], "cap_usd_month": None}])
        self.assertEqual(out["toasts"], [["Cap cleared · sub bill", False]])

    def test_every_read_of_the_metrics_document_says_so_whoever_asks(self):
        """Review of build/sd-4116: a panel that reads its own document (lane-runs.js, sd:14215) joins every read of
        the Metrics one, so each caller of the reader sends `metrics:read`: the first read, Read again and its r
        key, the palette's Read Metrics again, a landed write and its Undo, a refused write, and a new phases
        window, range or month."""
        out = self.run_page(WRITE + """R.n = [READS];
const step = async f => { await f(); await flush(); R.n.push(READS); };
await step(() => window.PAGE_AGAIN.run());
await step(() => window.PAGE_COMMANDS[0].run());
await step(() => { open('bill:capped'); FIELD_VALUES = { cap: '50' }; C.run(cmd('bill.cap'), OBJ.get('bill:capped')); });
await step(() => lastUndo().undo());
await step(() => { POSTED = () => [400, { error: 'a cap must be a finite number' }]; C.run(cmd('bill.cap'), OBJ.get('bill:capped')); });
await step(() => ELS['ph-window'].listeners.change[0]({ target: { type: 'select-one', dataset: { pick: 'window' }, value: '7d' }, currentTarget: { querySelectorAll: () => [...ELS['ph-window'].html.matchAll(/<select [^>]*data-pick="(\\w+)"/g)].map(m => ({ dataset: { pick: m[1] }, focus() { R.focus = m[1]; } })) } }));
await step(() => ELS.range.listeners.change[0]({ target: { type: 'select-one', dataset: { pick: 'range' }, value: '6mo' }, currentTarget: { querySelectorAll: () => [...ELS.range.html.matchAll(/<select [^>]*data-pick="(\\w+)"/g)].map(m => ({ dataset: { pick: m[1] }, focus() { R.focus = m[1]; } })) } }));
await step(() => ELS.month.listeners.change[0]({ target: { value: '2026-08' } }));""",
                            before="var READS = 0; document.addEventListener('metrics:read', () => { READS++; });\n")
        self.assertEqual(out["R"]["n"], [1, 2, 3, 4, 5, 6, 7, 8, 9])
        self.assertEqual(len(out["gets"]), 9, "one read of the document for each signal")

    def test_the_lane_queue_reads_with_each_metrics_read_on_the_page(self):
        """Review of build/sd-4116: metrics.js and lane-runs.js as the page loads them. Each read of the Metrics
        document comes with one of the lane queue: the first, Read again, the palette's, and a write's reread."""
        lane = (PLUGIN / "static" / "lane-runs.js").read_text(encoding="utf-8")
        with mock.patch(f"{__name__}.METRICS_JS", METRICS_JS + lane):
            out = self.run_page(WRITE + """await window.PAGE_AGAIN.run(); await flush();
await window.PAGE_COMMANDS[0].run(); await flush();
open('bill:capped'); FIELD_VALUES = { cap: '50' }; C.run(cmd('bill.cap'), OBJ.get('bill:capped')); await flush();""")
        self.assertEqual(out["gets"], ["/api/metrics/lane-runs?days=7", "/api/metrics"] * 4)

    def test_a_400_or_a_409_says_nothing_was_written_and_reads_again(self):
        for status, error in ((400, "a cap must be a finite number"), (409, "provider configuration changed; reload before saving")):
            with self.subTest(status=status):
                out = self.write(f"""POSTED = () => [{status}, {{ error: '{error}' }}];
open('bill:capped'); FIELD_VALUES = {{ cap: '50' }}; C.run(cmd('bill.cap'), OBJ.get('bill:capped')); await flush(); R.said = said();""")
                text = f"capped bill not changed: {error}. Nothing was written."
                self.assertEqual(out["toasts"], [[text, False]])
                self.assertEqual(out["R"]["said"], ["refused", text])
                self.assertEqual(out["gets"], ["/api/metrics", "/api/metrics"])

    def test_any_other_failure_or_no_answer_leaves_the_outcome_unknown(self):
        for answer, error in (("[503, { error: 'database is locked' }]", "database is locked"), ("(() => { throw new Error('connection reset'); })()", "connection reset"),
                              ("[403, { error: 'Open the dashboard again before saving.' }]", "Open the dashboard again before saving.")):
            with self.subTest(error=error):
                out = self.write(f"""POSTED = () => {answer};
open('bill:capped'); FIELD_VALUES = {{ cap: '50' }}; C.run(cmd('bill.cap'), OBJ.get('bill:capped')); await flush(); R.said = said(); R.det = ELS.details.html;""")
                text = f"Not known whether capped bill changed: {error.rstrip('.')}. Metrics was read again; check it before you act again."
                self.assertEqual(out["toasts"], [[text, False]])
                self.assertEqual(out["R"]["said"], ["unknown", text])
                self.assertIn('<span class="g-unknown" aria-hidden="true">▨</span>', out["R"]["det"])
                self.assertNotIn("not changed", json.dumps(out["toasts"]))

    def test_an_undo_that_fails_unknown_is_not_called_not_undone(self):
        out = self.write("""FIELD_VALUES = { cap: '50' }; C.run(cmd('bill.cap'), OBJ.get('bill:capped')); await flush();
POSTED = () => [502, { error: 'bad gateway' }]; lastUndo().undo(); await flush();""")
        self.assertEqual(out["toasts"][-1], ["Not known whether the undo landed on capped bill: bad gateway. Metrics was read again; check it before you act again.", False])

    def test_configure_posts_the_whole_configuration_with_blank_fields_kept(self):
        revision = self.doc()["controls"]["revision"]
        out = self.write("""FIELD_VALUES = { enabled: 'kimi, claude', reviewer: 'claude, kimi' }; C.run(cmd('providers.configure'), OBJ.get('sc:kimi')); await flush();
lastUndo().undo(); await flush();""")
        self.assertEqual(out["posts"][0][:2], ["/api/metrics/providers", {"revision": revision, "enabled": {"claude": True, "kimi": True},
                                                                         "orders": {"author": ["claude", "kimi"], "reviewer": ["claude", "kimi"], "fallback": []}}])
        self.assertEqual(out["posts"][1][:2], ["/api/metrics/providers", {"revision": "after-1", "enabled": {"claude": True, "kimi": True},
                                                                         "orders": {"author": ["claude", "kimi"], "reviewer": ["kimi", "claude"], "fallback": []}}])
        self.assertEqual(out["toasts"][0], ["Providers configured · kimi", True])

    def test_configure_disables_the_providers_left_out_and_refuses_an_unknown_name_before_posting(self):
        out = self.write("""FIELD_VALUES = { enabled: 'kimi' }; C.run(cmd('providers.configure'), OBJ.get('sc:kimi')); await flush();
FIELD_VALUES = { enabled: 'kimi, opus' }; C.run(cmd('providers.configure'), OBJ.get('sc:kimi')); await flush();""")
        self.assertEqual(out["posts"][0][1]["enabled"], {"claude": False, "kimi": True})
        self.assertEqual(len(out["posts"]), 1)
        self.assertEqual(out["toasts"][-1], ["kimi not changed: no provider opus; the registry names claude, kimi.", False])

    def test_the_reviewer_order_field_shows_each_ruled_reviewers_precision(self):
        """sd:16028: accepted over raised, by severity, beside the field that sets the order, and in Details. A
        reviewer with no ruled finding shows no figure; a failed read says so."""
        doc = self.doc()
        doc["accuracy"] = {**doc["accuracy"], "precision": {"kimi": [
            {"severity": "high", "accepted": 3, "raised": 4}, {"severity": "low", "accepted": 1, "raised": 2}]}}
        read = """R.help = cmd('providers.configure').fields(OBJ.get('sc:kimi')).map(f => f.help);
open('sc:kimi'); R.kimi = ELS.details.html; open('sc:claude'); R.claude = ELS.details.html;"""
        out = self.write(read, doc)["R"]
        self.assertEqual(out["help"][2], "Blank keeps it. Blocking findings accepted of raised, 30 days: "
                                         "kimi high 3/4 (75%), low 1/2 (50%).")
        self.assertEqual((out["help"][1], out["help"][3]), ("Blank keeps it.", "Blank keeps it."))
        self.assertIn("<dt>Accepted of raised, 30 days</dt><dd>high 3/4 (75%), low 1/2 (50%)</dd>", out["kimi"])
        self.assertIn("<dt>Accepted of raised, 30 days</dt><dd>no ruled finding</dd>", out["claude"])
        doc["accuracy"]["precision"] = {}
        self.assertEqual(self.write(read, doc)["R"]["help"][2], "Blank keeps it.")
        doc["accuracy"] = {"error": "OperationalError: database is locked"}
        out = self.write(read, doc)["R"]
        self.assertEqual(out["help"][2], "Blank keeps it. Reviewer accuracy was not read.")
        self.assertIn("<dt>Accepted of raised, 30 days</dt><dd>— (not read)</dd>", out["kimi"])

    def test_a_providers_details_name_its_place_in_each_order(self):
        out = self.write("open('sc:kimi'); R.det = ELS.details.html;")
        self.assertIn("<dt>Author order</dt><dd>2 of 2</dd>", out["R"]["det"])
        self.assertIn("<dt>Reviewer order</dt><dd>1 of 2</dd>", out["R"]["det"])


class TheLaneTimes(RealLane):
    """Pack sd:7233: Metrics' `lanes`, each managed lane's last 7 days, read by the pinned pack's `sd_lane.lane_times`
    from the entries' history rows (pack sd:6006); Queue no longer reads them."""

    def lanes(self):
        return metrics_screen.document(self.connection, now=NOW)["lanes"]

    def test_each_lane_carries_its_wait_and_gate_times_from_the_history_rows(self):
        self.store([{**self.seeds()[0], "id": "seed-timed", "item": 7, "status": "running", "step": "prepare",
                     "position": 7, "enqueued_at": "2026-09-06T10:00:00Z", "started_at": "2026-09-06T11:30:00Z"}])
        lanes = self.lanes()
        self.assertEqual((lanes["error"], [(lane["repo"], lane["path"]) for lane in lanes["lanes"]]),
                         ("", [("system", str(self.checkout))]))
        times = lanes["lanes"][0]["times"]
        self.assertEqual((times["entries"], times["wait"], times["gate"], times["over"]), (1, 5400, None, True))

    def test_a_failed_times_read_is_named_on_its_lane(self):
        lane_module = metrics_screen.pack_module("sd_lane")
        with patch_family(lane_module, "lane_times", side_effect=sqlite3.OperationalError("database is locked")):
            times = self.lanes()["lanes"][0]["times"]
        self.assertEqual(times, {"error": "the lane times were not read: OperationalError: database is locked"})

    def test_a_lane_whose_remote_names_no_github_repository_says_its_times_were_not_read(self):
        upsert_repo(self.connection, "/elsewhere/other", remote="git@example.invalid:x.git", managed=1)
        self.connection.commit()
        lanes = {lane["repo"]: lane["times"] for lane in self.lanes()["lanes"]}
        self.assertEqual(lanes["other"], {"error": "its remote names no GitHub repository, so it has no lane history"})

    def test_queue_reads_no_lane_times(self):
        from sd_dashboard import queue_screen

        self.assertFalse(hasattr(queue_screen, "times"))
        self.assertNotIn("times", queue_screen.document(self.connection, now=NOW)["lanes"][0])


class TheOldAddress(unittest.TestCase):
    def test_an_old_skills_address_opens_the_skills_plugins_usage_with_its_query(self):
        self.assertEqual(moved(METRICS_JS, path="/metrics", search="?row=sd-used", hash="#view=skills", pages={"Skills": "/skills"}),
                         [["replace", "/skills?row=sd-used#view=usage"]])
        # sd:11196: a former panel's address opens the group that holds it; a group's own stays.
        self.assertEqual(moved(METRICS_JS, path="/metrics", hash="#view=ci"), [["replace", "#view=flow"]])
        self.assertEqual(moved(METRICS_JS, path="/metrics", hash="#view=flow"), [])

    def test_with_no_skills_page_it_stays_on_metrics(self):
        self.assertEqual(moved(METRICS_JS, path="/metrics", hash="#view=skills", pages={"Metrics": "/metrics"}), [])


if __name__ == "__main__":
    unittest.main()
