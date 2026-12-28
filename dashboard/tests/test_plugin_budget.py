"""A plugin's monthly budget stops its next model run, and each run it starts leaves one cost row (sd:15847)."""

from __future__ import annotations

import json
import sqlite3
import unittest
from io import StringIO
from pathlib import Path
from unittest import mock

import sd_db
from sd_dashboard import metrics_screen, plugin_budget, realm_sweep
from sd_db import ledger, reads, record_cost, writes
from support import ScreenCase

REPLY = {"type": "result", "result": "read it\nRESULT: ok", "total_cost_usd": 0.42,
         "usage": {"input_tokens": 10, "output_tokens": 20}, "modelUsage": {"claude-fixture": {}}}

#: Stands for `claude`: keeps its argv, a line each, in `argv`, and answers with the file `reply`.
DOUBLE = '#!/bin/sh\nprintf "%s\\n" "$@" > argv\ncat reply\n'


class Budgeted(ScreenCase):
    def setUp(self):
        super().setUp()
        self.dir = Path(self.tmp.name)
        self.claude = self.dir / "claude"
        self.reply(json.dumps(REPLY))
        real = sd_db.connect
        opened = mock.patch.object(sd_db, "connect", lambda **options: real(self.path, **options))
        opened.start()
        self.addCleanup(opened.stop)

    def reply(self, text, script=DOUBLE):
        (self.dir / "reply").write_text(text, encoding="utf-8")
        self.claude.write_text(script, encoding="utf-8")
        self.claude.chmod(0o755)

    def budget(self, text):
        writes.set_setting(self.connection, plugin_budget.KEY, text)

    def spent(self, plugin, usd, at=None):
        row = record_cost(self.connection, source="run", plugin=plugin, usd=usd)
        if at:
            self.connection.execute("UPDATE cost SET timestamp = ? WHERE id = ?", (at, row))
        self.connection.commit()

    def rows(self):
        return [tuple(row) for row in self.connection.execute("SELECT plugin, usd FROM cost ORDER BY id")]

    def ask(self, timeout=20, **options):
        self.out = StringIO()
        with mock.patch.dict("os.environ", {"HOME": str(self.dir)}):
            return realm_sweep.ask([str(self.claude), "-p", "a question"], self.dir, timeout, self.out, **options)

    def argv(self):
        path = self.dir / "argv"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else None


class TheStop(Budgeted):
    def test_a_plugin_at_its_budget_starts_no_run_and_the_reason_says_why(self):
        self.budget("hoa 10")
        self.spent("hoa", 10.0)
        code, reason, rest = self.ask(plugin="hoa")
        self.assertEqual((code, rest, self.argv()), (realm_sweep.EXIT_ERROR, [], None))
        reopens = ledger.cap_period_end(ledger.cap_month())[:10]
        self.assertEqual(reason, f"the hoa plugin spent $10.00 of its $10.00 budget this month; "
                                 f"its model runs start again on {reopens} UTC")
        self.assertEqual(self.rows(), [("hoa", 10.0)], "a refused run leaves no row")

    def test_a_plugin_under_its_budget_runs_and_leaves_one_row(self):
        self.budget("hoa 10")
        self.spent("hoa", 9.99)
        self.assertEqual(self.ask(plugin="hoa"), (realm_sweep.EXIT_OK, "RESULT: ok", []))
        self.assertEqual(self.argv(), ["--output-format", "json", "-p", "a question"])
        self.assertEqual(self.out.getvalue(), "read it\nRESULT: ok\n", "the log holds the reply, not its JSON")
        row = self.connection.execute("SELECT * FROM cost ORDER BY id DESC").fetchone()
        self.assertEqual((row["plugin"], row["source"], row["usd"], row["tokens_in"], row["tokens_out"], row["model"]),
                         ("hoa", "run", 0.42, 10, 20, "claude-fixture"))
        self.assertEqual(len(self.rows()), 2)

    def test_last_month_and_another_plugin_do_not_count(self):
        self.budget("hoa 10\nmail 1\n")
        self.spent("hoa", 50.0, at="2020-01-31T23:59:59+00:00")
        self.spent("mail", 50.0)
        self.assertEqual(self.ask(plugin="hoa")[0], realm_sweep.EXIT_OK)

    def test_zero_stops_every_run_and_no_budget_stops_none(self):
        self.budget("hoa 0")
        self.assertIn("$0.00 of its $0.00", self.ask(plugin="hoa")[1])
        self.assertEqual(self.ask(plugin="mail")[0], realm_sweep.EXIT_OK)

    def test_without_a_plugin_the_run_is_as_before(self):
        self.budget("hoa 0")
        self.reply("did it\nRESULT: ok\n")
        self.assertEqual(self.ask(), (realm_sweep.EXIT_OK, "RESULT: ok", []))
        self.assertEqual((self.argv(), self.rows()), (["-p", "a question"], []))

    def test_a_budget_that_does_not_read_starts_no_run(self):
        """An unread budget is unknown, never absent."""
        self.budget("hoa ten")
        _, reason, _ = self.ask(plugin="hoa")
        self.assertIn("the hoa plugin's budget did not read, so no run started", reason)
        self.assertIn("'hoa ten'", reason)
        with mock.patch.object(sd_db, "connect", side_effect=OSError("disk gone")):
            code, reason, _ = self.ask(plugin="hoa")
        self.assertEqual((code, self.argv()), (realm_sweep.EXIT_ERROR, None))
        self.assertIn("OSError: disk gone", reason)

    def test_a_name_that_is_no_prefix_starts_no_run(self):
        for name in ("", "HOA", "hoa\n", "h"):
            with self.subTest(name=name):
                self.assertEqual(self.ask(plugin=name)[0], realm_sweep.EXIT_ERROR)
        self.assertEqual((self.argv(), self.rows()), (None, []))


class TheRow(Budgeted):
    def test_a_reply_that_is_not_json_is_judged_as_text_and_its_cost_is_unknown(self):
        for text in ("did it\nRESULT: ok", "[1]\nRESULT: ok", '"RESULT: ok"\nRESULT: ok'):
            with self.subTest(text=text):
                self.reply(text)
                self.assertEqual(self.ask(plugin="hoa"), (realm_sweep.EXIT_OK, "RESULT: ok", []))
                self.assertEqual(self.out.getvalue(), text + "\n")
        self.assertEqual(self.rows(), [("hoa", None)] * 3)

    def test_a_verbose_reply_is_a_list_whose_result_entry_is_the_reply(self):
        """With `verbose` on, in the settings or the argv, `--output-format json` prints every event in one list."""
        self.reply(json.dumps([{"type": "system"}, REPLY, "x"]))
        self.assertEqual(self.ask(plugin="hoa"), (realm_sweep.EXIT_OK, "RESULT: ok", []))
        self.assertEqual((self.out.getvalue(), self.rows()), ("read it\nRESULT: ok\n", [("hoa", 0.42)]))

    def test_an_amount_that_is_no_amount_is_unknown_never_zero(self):
        for usd in (None, "0.4", True, float("nan"), float("inf"), -1, 10 ** 400):
            with self.subTest(usd=usd):
                self.reply(json.dumps({**REPLY, "total_cost_usd": usd}))
                self.assertEqual(self.ask(plugin="hoa")[0], realm_sweep.EXIT_OK)
                self.assertEqual(self.rows()[-1], ("hoa", None))

    def test_a_run_past_its_time_leaves_one_unknown_row(self):
        self.reply("", script="#!/bin/sh\nsleep 30\n")
        self.assertEqual(self.ask(timeout=1, plugin="hoa")[1], "the run passed 1s and was stopped")
        self.assertEqual(self.rows(), [("hoa", None)])

    def test_a_failed_run_is_charged_and_still_fails(self):
        self.reply(json.dumps({**REPLY, "result": "out of turns"}), script=DOUBLE + "exit 1\n")
        self.assertEqual(self.ask(plugin="hoa")[:2], (realm_sweep.EXIT_ERROR, "claude exited 1: out of turns"))
        self.assertEqual(self.rows(), [("hoa", 0.42)])

    def test_a_missing_binary_leaves_no_row(self):
        self.claude.unlink()
        self.assertEqual(self.ask(plugin="hoa")[0], realm_sweep.EXIT_ERROR)
        self.assertEqual(self.rows(), [])

    def test_a_row_that_does_not_write_keeps_the_verdict_and_says_the_dollars(self):
        with mock.patch("sd_db.build_run.record_cost", side_effect=sqlite3.OperationalError("disk full")):
            self.assertEqual(self.ask(plugin="hoa"), (realm_sweep.EXIT_OK, "RESULT: ok", []))
        self.assertIn("the hoa run's cost, 0.42 dollars, was not recorded: OperationalError: disk full", self.out.getvalue())
        self.assertTrue(self.out.getvalue().endswith("RESULT: ok\n"), "the reply stays last in the log")

    def test_a_plugin_run_changes_nothing_on_the_provider_scorecard(self):
        """A run with no build counts there as a skipped call, and its dollars as the price of a review pass."""
        self.connection.execute("INSERT INTO provider (name) VALUES ('claude')")
        before = reads.scorecard(self.connection)
        record_cost(self.connection, source="run", plugin="hoa", provider="claude", usd=5.0)
        self.assertEqual(reads.scorecard(self.connection), before)


class TheSetting(unittest.TestCase):
    def test_the_lines_that_parse(self):
        self.assertEqual(plugin_budget.parse("hoa 10\n\n  mail   $2.50 \nlab 0\n"), ({"hoa": 10.0, "mail": 2.5, "lab": 0.0}, []))

    def test_each_line_that_does_not_is_named(self):
        for line in ("hoa", "hoa ten", "hoa -1", "hoa nan", "hoa inf", "hoa 1e3", "hoa 1 2", "HOA 1", "h 1", "hoa \u0661",
                     "hoa " + "9" * 400, "<b> 1"):
            with self.subTest(line=line[:20]):
                budgets, problems = plugin_budget.parse(f"mail 1\n{line}\n")
                self.assertEqual((budgets, len(problems)), ({"mail": 1.0}, 1))
                self.assertIn("line 2", problems[0])
                self.assertLess(len(problems[0]), 200)
        self.assertEqual(plugin_budget.parse("hoa 1\nhoa 2")[1], ["line 2 repeats hoa"])


class TheMonth(Budgeted):
    NOW = "2026-12-05T12:00:00Z"

    def month(self):
        return plugin_budget.month(self.connection, now=self.NOW)

    def test_each_plugin_shows_its_spend_beside_its_budget(self):
        at = "2026-12-02T10:00:00+00:00"
        self.budget("hoa 10\nlab 3\nzip 0")
        for plugin, usd in (("hoa", 10.0), ("hoa", 0.5), ("mail", 1.25), ("mail", None)):
            self.spent(plugin, usd, at=at)
        self.spent("hoa", 99.0, at="2026-11-30T23:59:59+00:00")
        self.assertEqual(self.month(), {"error": "", "month": "2026-12", "rows": [
            {"plugin": "hoa", "runs": 2, "unknown": 0, "spent": 10.5, "budget": 10.0, "state": "budget spent until 2027-01-01"},
            {"plugin": "lab", "runs": 0, "unknown": 0, "spent": 0.0, "budget": 3.0, "state": "open"},
            {"plugin": "mail", "runs": 2, "unknown": 1, "spent": 1.25, "budget": None, "state": "no budget"},
            # None recorded: its runs may pass no prefix, so the page claims no stop.
            {"plugin": "zip", "runs": 0, "unknown": 0, "spent": 0.0, "budget": 0.0, "state": "stop not confirmed"}]})
        self.assertEqual(metrics_screen.document(self.connection, now=self.NOW, month="2026-11")["plugins"], self.month(),
                         "the table is of this month whatever month Usage shows")

    def test_a_budget_row_that_does_not_parse_is_an_error_not_a_missing_budget(self):
        self.budget("hoa ten")
        with self.assertRaises(ValueError):
            self.month()
        self.assertIn("'hoa ten'", metrics_screen.document(self.connection, now=self.NOW)["plugins"]["error"])


if __name__ == "__main__":
    unittest.main()
