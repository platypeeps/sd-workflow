"""sd:7519. Every reviewing tier asks two readers, at once, and Claude's gets the ranked prompt.

The registry orders the readers; a tier's depth says how many must answer. The
first `depth` start together, a slot whose reader failed goes to the next one,
and the receipt keeps the registry's order whatever order the answers came in.
"""

from __future__ import annotations

import _thread
import datetime
import io
import json
import os
import pathlib
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time
import unittest
import urllib.request
from typing import Any

from tests.clean_env import clean_environment
from tests.test_sd_review import FakeRunner, ReviewFixture, namespace, sd_review

#: How long a fake reader waits for its partner before it calls the run serial.
PARTNER_SECONDS = 5

THREE_READERS = """
bills:
  first:  { cost: subscription }
  second: { cost: subscription }
  third:  { cost: subscription }
  fourth: { cost: subscription }

providers:
  codex:  { start: "codex exec", vendor: openai, bill: first, roles: [reviewer], reader: codex-json, env: [] }
  second: { start: "second exec", vendor: secondvendor, bill: second, roles: [reviewer], reader: codex-json, env: [] }
  third:  { start: "third exec", vendor: thirdvendor, bill: third, roles: [reviewer], reader: codex-json, env: [] }
  fourth: { start: "fourth exec", vendor: fourthvendor, bill: fourth, roles: [reviewer], reader: codex-json, env: [] }

roles:
  author: []
  reviewer: [codex, second, third, fourth]
"""

CLAUDE_AND_CODEX = """
bills:
  first:  { cost: subscription }
  second: { cost: subscription }

providers:
  codex:  { start: "codex exec", vendor: openai, bill: first, roles: [reviewer], reader: codex-json, env: [] }
  claude: { start: "claude exec", vendor: anthropic, bill: second, roles: [reviewer], reader: claude-json, env: [] }

roles:
  author: []
  reviewer: [codex, claude]
"""

CLEAN = sd_review.Completed(0, '{"findings": []}', "")
FAILED = sd_review.Completed(1, "", "runtime failed")
CLAUDE_CLEAN = sd_review.Completed(0, json.dumps({"type": "result", "subtype": "success",
                                                  "structured_output": {"findings": []}}), "")


def review_session(argv: Any) -> bool:
    """A review session, not the codex skill probe or its version read."""
    return list(argv[1:3]) != ["debug", "prompt-input"] and list(argv[1:]) != ["--version"]


class ParallelFixture(ReviewFixture):
    #: Operator 2026-11-23 cut every tier to one reader; these classes pin two to
    #: keep the parallel path (both readers, dedup, fallback beside a running one) tested.
    reviewing_depth = 2

    def prepare(self, registry: str | None = None, consent: str | None = None) -> pathlib.Path:
        if registry is not None:
            (self.registry_home / ".local/share/sd/providers.yaml").write_text(registry, encoding="utf-8")
        root = self.make_repo()
        if consent is not None:
            (root / "CLAUDE.local.md").write_text(
                "<!-- SD-AI-COMMAND-PACK:LOCAL:START -->\n"
                f"{sd_review.sd_lib.CONSENT_KEY}: {consent}\n"
                "<!-- SD-AI-COMMAND-PACK:LOCAL:END -->\n", encoding="utf-8")
        (root / "src.py").write_text("the_review_subject = 123\n", encoding="utf-8")
        self.stub_policy({"default_tier": "standard"})
        return root

    def review(self, root: pathlib.Path, runner: Any, **options: Any) -> dict[str, Any]:
        return sd_review.review(root, namespace(**options), runner, self.environment(), self.chatgpt_home())


class ShippedDepth(unittest.TestCase):
    def test_deep_asks_two_readers_standard_and_cheap_one(self) -> None:
        """Operator 2026-12-11 (sd:13592, amends sd:12530): two at once on deep only."""
        for tier, depth in (("cheap", 1), ("standard", 1), ("deep", 2)):
            with self.subTest(tier=tier):
                self.assertEqual(sd_review.sd_route.TIER_DEPTH[tier], depth)
        self.assertEqual(sd_review.sd_route.DEFAULT_DEPTH, 2)
        self.assertEqual(sd_review.sd_route.TIER_DEPTH["skip"], 0)


class TwoReadersAtOnce(ParallelFixture):

    def test_a_lensed_brief_that_routes_to_skip_still_asks_one_reader(self) -> None:
        """The floor reads it at all; two readers are deep's alone (sd:13592)."""
        root = self.prepare()
        (root / "src.py").unlink()
        (root / "brief.md").write_text("# A brief\n", encoding="utf-8")
        for options in ({"lens": "research-brief"}, {"challenge": True}):
            with self.subTest(options=options):
                planned = self.review(root, FakeRunner(), explain=True, **options)
                self.assertEqual(planned["route"]["tier"], "skip")
                self.assertEqual(planned["requested_reviews"], 1)
                self.assertEqual(planned["providers"], ["codex"])

    def test_the_two_readers_run_at_the_same_time(self) -> None:
        root = self.prepare()
        barrier = threading.Barrier(2, timeout=PARTNER_SECONDS)

        def meets_its_partner(argv: Any, env: Any, cwd: Any, timeout: int) -> Any:
            if not review_session(argv):
                return sd_review.Completed(0, "[]", "")
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                return sd_review.Completed(1, "", "the other reader never ran beside this one")
            return CLEAN

        runner = FakeRunner({"codex": meets_its_partner, "second": meets_its_partner})
        result = self.review(root, runner)
        self.assertEqual((result["requested_reviews"], result["completed_reviews"]), (2, 2), result["outcomes"])
        self.assertEqual(result["status"], "clean")
        self.assertEqual(result["reviewed_by"], ["codex", "second"])

    def test_a_failed_slot_goes_to_the_next_reader_while_the_other_still_runs(self) -> None:
        root = self.prepare(THREE_READERS, "codex@codex, second@second, third@third, fourth@fourth")
        third_started = threading.Event()

        def waits_for_third(argv: Any, env: Any, cwd: Any, timeout: int) -> Any:
            return CLEAN if third_started.wait(PARTNER_SECONDS) else sd_review.Completed(1, "", "third never ran beside second")

        def third(argv: Any, env: Any, cwd: Any, timeout: int) -> Any:
            third_started.set()
            return CLEAN

        def codex(argv: Any, env: Any, cwd: Any, timeout: int) -> Any:
            return FAILED if review_session(argv) else sd_review.Completed(0, "[]", "")

        runner = FakeRunner({"codex": codex, "second": waits_for_third, "third": third})
        result = self.review(root, runner)
        self.assertEqual(result["status"], "clean", result["outcomes"])
        self.assertEqual(result["reviewed_by"], ["second", "third"])
        self.assertEqual([row["backend"] for row in result["outcomes"]], ["codex", "second", "third"])
        self.assertEqual(result["remaining"], [])
        self.assertNotIn("fourth", [pathlib.Path(call["argv"][0]).name for call in runner.calls])

    def test_outcomes_keep_the_registry_order_whatever_finishes_first(self) -> None:
        root = self.prepare()
        second_answered = threading.Event()

        def codex(argv: Any, env: Any, cwd: Any, timeout: int) -> Any:
            if review_session(argv):
                second_answered.wait(PARTNER_SECONDS)
                time.sleep(0.05)
            return CLEAN if review_session(argv) else sd_review.Completed(0, "[]", "")

        def second(argv: Any, env: Any, cwd: Any, timeout: int) -> Any:
            second_answered.set()
            return CLEAN

        result = self.review(root, FakeRunner({"codex": codex, "second": second}))
        self.assertEqual([row["backend"] for row in result["outcomes"]], ["codex", "second"])
        self.assertEqual(result["reviewed_by"], ["codex", "second"])

    def test_a_finding_both_readers_report_is_listed_once(self) -> None:
        """Two readers, one finding: adjudication takes a row per finding, so a copy is a second row to dispute."""
        root = self.prepare()

        def answer(*summaries: str) -> sd_review.Completed:
            return sd_review.Completed(0, json.dumps({"findings": [
                {"path": "src.py", "line": 1, "severity": "high", "instances": ["src.py:1"], "family": "correctness", "summary": text,
                 "evidence": "python3 src.py: Traceback"}
                for text in summaries]}), "")

        def codex(argv: Any, env: Any, cwd: Any, timeout: int) -> Any:
            return answer("the value is wrong") if review_session(argv) else sd_review.Completed(0, "[]", "")

        def second(argv: Any, env: Any, cwd: Any, timeout: int) -> Any:
            return answer("the value is wrong", "the name is wrong")

        result = self.review(root, FakeRunner({"codex": codex, "second": second}))
        self.assertEqual(result["reviewed_by"], ["codex", "second"])
        self.assertEqual([(row["summary"], row["backend"]) for row in result["findings"]],
                         [("the value is wrong", "codex"), ("the name is wrong", "second")])

    def test_two_failures_leave_the_review_incomplete_and_name_both(self) -> None:
        root = self.prepare()

        def fails(argv: Any, env: Any, cwd: Any, timeout: int) -> Any:
            return FAILED if review_session(argv) else sd_review.Completed(0, "[]", "")

        result = self.review(root, FakeRunner({"codex": fails, "second": fails}))
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual((result["requested_reviews"], result["completed_reviews"]), (2, 0))
        self.assertEqual(result["remaining"], ["codex", "second"])


class AShortChainSaysSo(ParallelFixture):
    """#43332: depth is min(2, eligible readers); sd:12530: best effort, so a short chain is no shortfall."""

    def test_one_eligible_reader_reviews_and_names_no_shortfall(self) -> None:
        root = self.prepare(THREE_READERS, "codex@codex")
        result = self.review(root, FakeRunner())
        self.assertEqual((result["requested_reviews"], result["completed_reviews"]), (1, 1), result.get("outcomes"))
        self.assertEqual(result["status"], "clean")
        self.assertIsNone(result["review_shortfall"])
        stream = io.StringIO()
        sd_review.render(result, stream)
        self.assertNotIn("eligible", stream.getvalue())

    def test_two_eligible_readers_name_no_shortfall(self) -> None:
        result = self.review(self.prepare(), FakeRunner())
        self.assertIsNone(result["review_shortfall"])
        stream = io.StringIO()
        sd_review.render(result, stream)
        self.assertNotIn("eligible", stream.getvalue())


class ClaudeGetsTheRankedPrompt(ParallelFixture):
    def test_only_the_claude_reader_is_asked_to_trace_and_rank(self) -> None:
        root = self.prepare(CLAUDE_AND_CODEX, "codex@codex, claude@claude")
        read: list[str] = []

        def claude(argv: Any, env: Any, cwd: Any, timeout: int) -> Any:
            subject = pathlib.Path(argv[-1].split(" ", 2)[1])
            read.append(subject.read_text(encoding="utf-8"))
            return CLAUDE_CLEAN

        runner = FakeRunner({"claude": claude})
        for name in ("claude", "codex"):
            result = self.review(root, runner, provider=name)
            self.assertEqual(result["reviewed_by"], [name], result["outcomes"])
        sessions = [call for call in runner.calls if call["argv"][0] == "codex" and review_session(call["argv"])]
        self.assertEqual(len(read), 1)
        self.assertEqual(len(sessions), 1)
        for phrase in ("trace each changed function to its callers", "Rank findings by likely production impact"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, read[0])
                self.assertNotIn(phrase, sessions[0]["stdin"])



class EachReaderReportsItsTimeAndCost(ParallelFixture):
    """pack sd:8503: a rule such as "drop the Claude reader past 5 min or $3"
    needs each reader's wall time and cost in its own outcome."""

    def test_each_outcome_carries_its_wall_time_and_the_claude_cost(self) -> None:
        root = self.prepare(CLAUDE_AND_CODEX, "codex@codex, claude@claude")
        envelope = {"type": "result", "subtype": "success", "structured_output": {"findings": []},
                    "total_cost_usd": 1.25, "usage": {"input_tokens": 10, "cache_creation_input_tokens": 200,
                                                     "cache_read_input_tokens": 3000, "output_tokens": 40}}

        def claude(argv: Any, env: Any, cwd: Any, timeout: int) -> Any:
            time.sleep(0.2)
            return sd_review.Completed(0, json.dumps(envelope), "")

        result = self.review(root, FakeRunner({"claude": claude}))
        self.assertEqual(result["reviewed_by"], ["codex", "claude"], result["outcomes"])
        rows = {row["backend"]: row for row in result["outcomes"]}
        for name, row in rows.items():
            with self.subTest(reader=name):
                started = datetime.datetime.fromisoformat(row["started"])
                finished = datetime.datetime.fromisoformat(row["finished"])
                self.assertIsNotNone(started.tzinfo)
                self.assertLessEqual(started, finished)
                self.assertGreaterEqual(row["wall_seconds"], 0)
        self.assertGreaterEqual(rows["claude"]["wall_seconds"], 0.2)
        self.assertEqual(rows["claude"]["cost"], {"usd": 1.25, "input_tokens": 3210, "output_tokens": 40,
                                                  "uncached_input_tokens": 10, "cache_write_input_tokens": 200,
                                                  "cache_read_input_tokens": 3000})
        self.assertIsNone(rows["codex"]["cost"])

    def test_the_codex_outcome_carries_its_stderr_total(self) -> None:
        root = self.prepare(CLAUDE_AND_CODEX, "codex@codex, claude@claude")
        base = FakeRunner()

        def codex(argv: Any, env: Any, cwd: Any, timeout: int) -> Any:
            answer = base(argv, env, cwd, timeout)
            return answer._replace(stderr=answer.stderr + "tokens used\n4,321\n")

        result = self.review(root, FakeRunner({"codex": codex}))
        rows = {row["backend"]: row for row in result["outcomes"]}
        self.assertEqual(rows["codex"]["cost"], {"usd": None, "input_tokens": None, "output_tokens": None,
                                                 "total_tokens": 4321}, result["outcomes"])

    def test_codex_reports_the_total_its_stderr_names(self) -> None:
        """sd:10205: 0 of 186 Codex outcomes in seven days carried usage; codex prints only a total."""
        tail = "hook: Stop Completed\ntokens used\n37,640\n"
        self.assertEqual(sd_review.reader_cost("codex-json", "", tail),
                         {"usd": None, "input_tokens": None, "output_tokens": None, "total_tokens": 37640})
        self.assertEqual(sd_review.reader_cost("codex-json", "", "tokens used\n12\ntokens used\n1,234,567"),
                         {"usd": None, "input_tokens": None, "output_tokens": None, "total_tokens": 1234567})
        for stderr in ("", "tokens used\n", "tokens used\n12,34", "tokens used\n-5", "tokens used: 40",
                       "tokens used\n40 then more\n", "tokens used\n٣٤", "tokens used\n" + "9" * 14,
                       "<b>tokens used</b>\n40", "xtokens used\n40"):
            with self.subTest(stderr=stderr):
                self.assertIsNone(sd_review.reader_cost("codex-json", "", stderr))
        self.assertIsNone(sd_review.reader_cost("claude-json", "", "tokens used\n40"))

    def test_a_claude_envelope_without_cost_reports_none(self) -> None:
        odd = ('{"total_cost_usd": NaN}', '{"total_cost_usd": Infinity}', '{"total_cost_usd": -1}',
               '{"total_cost_usd": true}', '{"total_cost_usd": 1e400}', '{"total_cost_usd": null}')
        for stdout in ("", "not json", json.dumps({"type": "result", "total_cost_usd": "1"}), json.dumps([1]), *odd):
            with self.subTest(stdout=stdout):
                self.assertIsNone(sd_review.reader_cost("claude-json", stdout))
        self.assertIsNone(sd_review.reader_cost("codex-json", json.dumps({"total_cost_usd": 1.0})))
        self.assertEqual(sd_review.reader_cost("claude-json", json.dumps({"total_cost_usd": 0, "usage": {
            "input_tokens": 10**13, "output_tokens": -1}})), {"usd": 0, "input_tokens": None, "output_tokens": None,
                                                                "uncached_input_tokens": None, "cache_write_input_tokens": None,
                                                                "cache_read_input_tokens": None})


DRIVER = textwrap.dedent("""
    import pathlib, sys
    sys.path.insert(0, sys.argv[1])
    from tests.test_sd_review import sd_review
    out = pathlib.Path(sys.argv[2])
    child = "import os, pathlib, sys, time; pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(120)"
    def run_one(name):
        return sd_review.subprocess_runner([sys.executable, "-c", child, str(out / name)], {}, out, 300)
    sd_review.sd_lib.fill_slots(["a", "b"], 2, run_one, lambda answer: True, sd_review.READER_GROUPS)
""")

#: A url reader on a server that accepts and never answers, beside a process reader.
STALLED_DRIVER = textwrap.dedent("""
    import pathlib, socket, sys, urllib.request
    sys.path.insert(0, sys.argv[1])
    from tests.test_sd_review import sd_review
    out = pathlib.Path(sys.argv[2])
    stalled = socket.socket()
    stalled.bind(("127.0.0.1", 0))
    stalled.listen(4)
    child = "import os, pathlib, sys, time; pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(120)"
    def run_one(name):
        if name == "url":
            (out / "url").write_text("asked")
            return urllib.request.urlopen(f"http://127.0.0.1:{stalled.getsockname()[1]}/", timeout=120)
        return sd_review.subprocess_runner([sys.executable, "-c", child, str(out / name)], {}, out, 300)
    sd_review.sd_lib.fill_slots(["url", "a"], 2, run_one, lambda answer: True, sd_review.READER_GROUPS)
""")

#: Well under the phase timeout the stalled reads above wait for (120 s).
PROMPT_EXIT_SECONDS = 15


class ATermEndsBothReaders(ParallelFixture):
    def test_a_sigterm_to_the_review_ends_every_reader_group(self) -> None:
        """Only the main thread hears SIGTERM (`sd_lib.term_ends_group`); the readers run in threads."""
        out = self.tmp / "groups"
        out.mkdir()
        driver = subprocess.Popen([sys.executable, "-c", DRIVER, str(pathlib.Path(__file__).resolve().parents[1]), str(out)],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(driver.kill)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not all((out / name).is_file() and (out / name).read_text() for name in "ab"):
            time.sleep(0.05)
        pids = [int((out / name).read_text()) for name in "ab"]
        for pid in pids:
            self.addCleanup(lambda pid=pid: _quietly_kill(pid))
        driver.send_signal(signal.SIGTERM)
        _out, errors = driver.communicate(timeout=30)
        self.assertEqual(driver.returncode, -signal.SIGTERM, errors)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and any(_alive(pid) for pid in pids):
            time.sleep(0.05)
        self.assertEqual([pid for pid in pids if _alive(pid)], [])

    def test_a_sigterm_beside_a_stalled_url_read_ends_promptly(self) -> None:
        """A url reader leads no group: the review must not wait out its read."""
        out = self.tmp / "stalled"
        out.mkdir()
        driver = subprocess.Popen([sys.executable, "-c", STALLED_DRIVER, str(pathlib.Path(__file__).resolve().parents[1]), str(out)],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(driver.kill)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not all((out / name).is_file() and (out / name).read_text() for name in ("url", "a")):
            time.sleep(0.05)
        pid = int((out / "a").read_text())
        self.addCleanup(_quietly_kill, pid)
        sent = time.monotonic()
        driver.send_signal(signal.SIGTERM)
        try:
            _out, errors = driver.communicate(timeout=PROMPT_EXIT_SECONDS)
        except subprocess.TimeoutExpired:
            self.fail(f"sd-review still running {PROMPT_EXIT_SECONDS}s after SIGTERM: it waits on the stalled url read")
        self.assertEqual(driver.returncode, -signal.SIGTERM, errors)
        self.assertLess(time.monotonic() - sent, PROMPT_EXIT_SECONDS)
        self.assertFalse(_alive(pid), "the process reader's group outlived the review")


class AnyExitEndsTheReaders(unittest.TestCase):
    """Round 1 class: a reader group outlives the review on a non-normal exit of `fill_slots`.

    Each test starts a real `sleep` group in a reader thread, ends the dispatch
    another way than SIGTERM, and asks that the group and its thread are gone
    when `fill_slots` returns: `review()`'s `finally` gives the gate slot back then.
    """

    def setUp(self) -> None:
        self.groups = sd_review.sd_lib.ThreadGroups()
        self.pids: list[int] = []
        self.started = threading.Event()

    def sleeper(self, seconds: float = 60, timeout: float = 60) -> Any:
        hook = self.groups.group_hook()

        def heard(pid: int | None) -> None:
            if pid is not None:
                self.pids.append(pid)
                self.addCleanup(_quietly_kill, pid)
                self.started.set()
            hook(pid)
        return sd_review.sd_lib.run_group(["sleep", str(seconds)], cwd=pathlib.Path.cwd(), env=dict(os.environ),
                                          timeout=timeout, started=heard)

    def assert_nothing_left(self) -> None:
        self.assertTrue(self.pids, "no reader group started")
        self.assertEqual([pid for pid in self.pids if _alive(pid)], [], "a reader group outlived fill_slots")
        self.assertEqual([t.name for t in threading.enumerate() if t.name.startswith("sd-slot")], [])

    def test_a_ctrl_c_ends_every_reader_group_before_fill_slots_returns(self) -> None:
        def interrupt_once_started() -> None:
            if self.started.wait(10):
                _thread.interrupt_main()
        threading.Thread(target=interrupt_once_started, daemon=True).start()
        with self.assertRaises(KeyboardInterrupt):
            sd_review.sd_lib.fill_slots(["a", "b"], 2, lambda _item: self.sleeper(), lambda _answer: True, self.groups)
        self.assert_nothing_left()

    def test_a_reader_that_raises_ends_the_other_readers_group(self) -> None:
        def run_one(item: str) -> Any:
            if item == "b":
                return self.sleeper()
            self.started.wait(10)
            raise RuntimeError("reader a failed outside its group")
        with self.assertRaisesRegex(RuntimeError, "reader a failed"):
            sd_review.sd_lib.fill_slots(["a", "b"], 2, run_one, lambda _answer: True, self.groups)
        self.assert_nothing_left()

    def test_a_counting_rule_that_raises_ends_the_other_readers_group(self) -> None:
        def run_one(item: str) -> Any:
            return self.sleeper() if item == "b" else self.started.wait(10)
        def counted(answer: Any) -> bool:
            raise ValueError("unreadable answer")
        with self.assertRaisesRegex(ValueError, "unreadable answer"):
            sd_review.sd_lib.fill_slots(["a", "b"], 2, run_one, counted, self.groups)
        self.assert_nothing_left()

    def test_after_an_interrupted_dispatch_the_next_one_runs_its_readers(self) -> None:
        self.test_a_reader_that_raises_ends_the_other_readers_group()
        answers = sd_review.sd_lib.fill_slots(
            ["a"], 1, lambda _item: self.sleeper(seconds=0.2).returncode, lambda _answer: True, self.groups)
        self.assertEqual(answers, [0], "a later dispatch's group was ended as it started")

    def test_a_ctrl_c_beside_a_stalled_url_read_returns_promptly(self) -> None:
        stalled = socket.socket()
        self.addCleanup(stalled.close)
        stalled.bind(("127.0.0.1", 0))
        stalled.listen(4)
        url_asked = threading.Event()

        def run_one(item: str) -> Any:
            if item == "url":
                url_asked.set()
                return urllib.request.urlopen(f"http://127.0.0.1:{stalled.getsockname()[1]}/", timeout=120)
            return self.sleeper()

        def interrupt_once_both_run() -> None:
            if self.started.wait(10) and url_asked.wait(10):
                _thread.interrupt_main()
        threading.Thread(target=interrupt_once_both_run, daemon=True).start()
        began = time.monotonic()
        with self.assertRaises(KeyboardInterrupt):
            sd_review.sd_lib.fill_slots(["url", "a"], 2, run_one, lambda _answer: True, self.groups)
        self.assertLess(time.monotonic() - began, PROMPT_EXIT_SECONDS, "Ctrl-C waited on the stalled url read")
        self.assertEqual([pid for pid in self.pids if _alive(pid)], [], "a reader group outlived fill_slots")
        left = [t for t in threading.enumerate() if t.name.startswith("sd-slot")]
        self.assertTrue(all(t.daemon for t in left), "an abandoned url reader would hold the interpreter's exit")

    def test_a_reader_past_its_phase_timeout_ends_its_own_group(self) -> None:
        def run_one(_item: str) -> str:
            try:
                self.sleeper(timeout=0.5)
            except sd_review.sd_lib.GroupTimeout:
                return "timed out"
            return "finished"
        self.assertEqual(sd_review.sd_lib.fill_slots(["a"], 1, run_one, lambda _answer: False, self.groups), ["timed out"])
        self.assert_nothing_left()


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _quietly_kill(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


class AnUnreadyFirstReaderIsNotThePlan(ParallelFixture):
    """sd:10231: at one reader, an unready first entry was the plan's sole provider.

    Readiness counted the ready second entry toward the depth and passed, yet
    `providers` named the first, and the run spent an attempt on it before the
    slot fell to the second. The ready reader now leads the plan."""

    reviewing_depth = 1

    def test_the_ready_reader_leads_and_the_unready_one_is_the_fallback(self) -> None:
        root = self.prepare(THREE_READERS, "codex@codex, second@second")
        (self.tool_bin / "codex").unlink()  # codex is not installed: executable_missing
        explained = self.review(root, FakeRunner(), explain=True)
        self.assertEqual(explained["readiness"]["status"], "ready", explained["readiness"])
        self.assertEqual(explained["providers"], ["second"])
        self.assertEqual(explained["fallback_candidates"], ["codex"])
        runner = FakeRunner()
        result = self.review(root, runner)
        self.assertEqual(result["reviewed_by"], ["second"])
        self.assertNotIn("codex", [call["argv"][0] for call in runner.calls if review_session(call["argv"])])


class AnUnreadySecondReaderLeavesTheReadyOneToReview(ParallelFixture):
    """sd:12530 review: at two readers, one unready entry blocked the review.

    Readiness counted two requested against one runnable and refused, so the
    ready reader never ran. The depth is now cut to the ready readers."""

    def test_the_ready_reader_reviews_alone(self) -> None:
        root = self.prepare(THREE_READERS, "codex@codex, second@second")
        (self.tool_bin / "second").unlink()  # second is not installed: executable_missing
        explained = self.review(root, FakeRunner(), explain=True)
        self.assertEqual(explained["readiness"]["status"], "ready", explained["readiness"])
        self.assertEqual(explained["providers"], ["codex"])
        self.assertEqual(explained["fallback_candidates"], ["second"])
        result = self.review(root, FakeRunner())
        self.assertEqual(result["status"], "clean", result.get("outcomes"))
        self.assertEqual(result["reviewed_by"], ["codex"])
        self.assertEqual((result["requested_reviews"], result["completed_reviews"]), (1, 1))
        self.assertIsNone(result["review_shortfall"])

    def test_no_ready_reader_still_refuses(self) -> None:
        root = self.prepare(THREE_READERS, "codex@codex, second@second")
        (self.tool_bin / "codex").unlink()
        (self.tool_bin / "second").unlink()
        explained = self.review(root, FakeRunner(), explain=True)
        self.assertEqual(explained["readiness"]["status"], "blocked")
        self.assertEqual(explained["requested_reviews"], 1)


class OneReaderCrashesAtRuntime(ParallelFixture):
    """sd:12530: depth 2 is best effort (operator ruling, note #113603).

    Both readers were ready, so the plan asked two; one crashed while it ran.
    The lead receipt refused 1 of 2, so the other reader's blocker never
    reached adjudicate, and its clean answer was no pass. Whoever answered
    is the review."""

    def run_with(self, answer: sd_review.Completed) -> dict[str, Any]:
        def codex(argv: Any, env: Any, cwd: Any, timeout: int) -> Any:
            return answer if review_session(argv) else sd_review.Completed(0, "[]", "")

        def second(argv: Any, env: Any, cwd: Any, timeout: int) -> Any:
            return FAILED

        result = self.review(self.prepare(), FakeRunner({"codex": codex, "second": second}))
        self.assertEqual((result["requested_reviews"], result["completed_reviews"]), (1, 1), result["outcomes"])
        self.assertEqual([row["status"] for row in result["outcomes"]], [result["outcomes"][0]["status"], "unavailable"])
        return result

    def recorded_reason(self, result: dict[str, Any]) -> str | None:
        head = result["subject"]["head"]
        imported = type("Imported", (), {"module": object(), "problem": None})()
        return sd_review.unrecorded_reason(result, head, head, "branch", imported, result["binding"])

    def test_the_answered_readers_blocker_is_recorded(self) -> None:
        result = self.run_with(sd_review.Completed(0, json.dumps({"findings": [
            {"path": "src.py", "line": 1, "severity": "high", "instances": ["src.py:1"], "family": "correctness",
             "summary": "the value is wrong", "evidence": "python3 src.py: Traceback"}]}), ""))
        self.assertEqual(result["status"], "blocking")
        self.assertEqual([row["summary"] for row in sd_review._blockers(result)["findings"]], ["the value is wrong"])
        self.assertIsNone(self.recorded_reason(result))

    def test_a_clean_answer_is_a_normal_pass(self) -> None:
        result = self.run_with(CLEAN)
        self.assertEqual(result["status"], "clean", result["outcomes"])
        self.assertEqual(result["remaining"], [])
        self.assertIsNone(self.recorded_reason(result))
        import sd_ship_history  # noqa: PLC0415 - the lane's own reading of a whole pass
        self.assertTrue(sd_ship_history.completed_depth(result))

    @staticmethod
    def completed_line(result: dict[str, Any]) -> str:
        stream = io.StringIO()
        sd_review.render(result, stream)
        return next(line.strip() for line in stream.getvalue().splitlines() if "completed  " in line)

    def test_the_report_keeps_the_depth_the_policy_asked(self) -> None:
        """sd:15852: `requested_reviews` falls to the readers that answered (sd:12530), so a deep change one reader
        read looked like a standard one. `asked_reviews` keeps the asked depth, and the text output names it."""
        short = self.run_with(CLEAN)
        self.assertEqual((short.get("asked_reviews"), short["requested_reviews"]), (2, 1))
        self.assertEqual(self.completed_line(short), "completed   1/1 reviews of 2 asked (codex)")

    def test_a_whole_review_names_no_asked_depth_in_its_text(self) -> None:
        whole = self.review(self.prepare(), FakeRunner())
        self.assertEqual((whole.get("asked_reviews"), whole["requested_reviews"]), (2, 2))
        self.assertEqual(self.completed_line(whole), "completed   2/2 reviews (codex, second)")


class AParallelReportIsVerified(ParallelFixture):
    """sd:12757 (third sd:12530 advisory): the report a parallel pass writes, with a blocker two readers
    merged into one row or one reader failed beside, is the prior report `--verify-report` reads."""

    BLOCKER = {"path": "src.py", "line": 1, "severity": "high", "instances": ["src.py:1"], "family": "correctness",
               "summary": "the value is wrong", "evidence": "python3 src.py: Traceback"}

    def branch_report(self, second_answer: sd_review.Completed) -> tuple[pathlib.Path, str, pathlib.Path, str]:
        root = self.prepare()
        subprocess.run(["git", "checkout", "-q", "-b", "topic"], cwd=root, check=True, capture_output=True, env=clean_environment())
        subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True, env=clean_environment())
        subprocess.run(["git", "commit", "-q", "-m", "change"], cwd=root, check=True, capture_output=True, env=clean_environment())
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True, env=clean_environment()).strip()
        blocking = sd_review.Completed(0, json.dumps({"findings": [self.BLOCKER]}), "")

        def codex(argv: Any, env: Any, cwd: Any, timeout: int) -> Any:
            return blocking if review_session(argv) else sd_review.Completed(0, "[]", "")

        prior = self.review(root, FakeRunner({"codex": codex, "second": lambda *_a, **_k: second_answer}), scope="branch")
        self.assertEqual(prior["status"], "blocking", prior["outcomes"])
        report = self.tmp / "prior.json"
        report.write_text(json.dumps(prior), encoding="utf-8")
        (root / "src.py").write_text("the_review_subject = 124\n", encoding="utf-8")
        subprocess.run(["git", "commit", "-q", "-am", "fix"], cwd=root, check=True, capture_output=True, env=clean_environment())
        return root, head, report, prior["covers_from"]

    def test_a_merged_or_failed_reader_blocker_is_read_by_verify(self) -> None:
        blocking = sd_review.Completed(0, json.dumps({"findings": [self.BLOCKER]}), "")
        fixed = sd_review.Completed(0, json.dumps({"findings": [], "verdicts": [
            {"id": "B1", "verdict": "fixed", "evidence": "python3 src.py: exit 0"}]}), "")
        for label, second in (("merged", blocking), ("failed reader", FAILED)):
            for verdict, status in ((CLEAN, "blocking"), (fixed, "clean")):
                with self.subTest(label, status=status):
                    self.tmp = self.tmp / f"{label.replace(' ', '-')}-{status}"
                    self.tmp.mkdir()
                    root, head, report, chain = self.branch_report(second)
                    result = self.review(root, FakeRunner({"codex": verdict, "second": verdict}), scope="branch",
                                         base=head, verify_report=str(report))
                    self.assertEqual((result["subject"]["base"], result["status"]), (head, status), result["findings"])
                    self.assertEqual(result["covers_from"], chain, "the verify pass lost its prior's chain")
                    self.assertEqual(result["reviewed_by"], ["codex", "second"])


CODEX_AGY_THIRD = """
bills:
  first:  { cost: subscription }
  second: { cost: subscription }
  third:  { cost: subscription }

providers:
  codex:  { start: "codex exec", vendor: openai, bill: first, roles: [reviewer], reader: codex-json, env: [] }
  agy:    { start: "agy", model: gemini-3.1-pro-high, vendor: google, bill: second, roles: [reviewer],
            reader: agy-json, env: [] }
  third:  { start: "third exec", vendor: thirdvendor, bill: third, roles: [reviewer], reader: codex-json, env: [] }

roles:
  author: []
  reviewer: [codex, agy, third]
"""


class AnAgyExitThreeFreesItsSlot(ParallelFixture):
    """sd:13054: agy exits 3 on a spent quota; it says why, and the next ready reader takes its slot."""

    def test_the_next_ready_reader_answers_in_its_place(self) -> None:
        (self.tool_bin / "agy").write_text("#!/usr/bin/env python3\nraise SystemExit('fixture must use FakeRunner')\n")
        (self.tool_bin / "agy").chmod(0o700)
        root = self.prepare(CODEX_AGY_THIRD, "codex@codex, agy@agy, third@third")
        spent = sd_review.Completed(3, "", "Error: RESOURCE_EXHAUSTED (code 8): try again later\n")
        result = self.review(root, FakeRunner({"agy": spent}))
        self.assertEqual(result["reviewed_by"], ["codex", "third"], result["outcomes"])
        self.assertEqual((result["requested_reviews"], result["completed_reviews"]), (2, 2))
        self.assertEqual(result["status"], "clean")
        agy = next(row for row in result["outcomes"] if row["backend"] == "agy")
        self.assertEqual(agy["status"], sd_review.RATE_LIMITED)
        self.assertTrue(agy["detail"].startswith("agy skipped (quota): stopped on its rate limit (exit 3)"), agy["detail"])
        self.assertTrue(agy["detail"].endswith(": Error: RESOURCE_EXHAUSTED (code 8): try again later"), agy["detail"])

    def test_an_exit_three_with_no_quota_word_still_frees_its_slot(self) -> None:
        (self.tool_bin / "agy").write_text("#!/usr/bin/env python3\nraise SystemExit('fixture must use FakeRunner')\n")
        (self.tool_bin / "agy").chmod(0o700)
        root = self.prepare(CODEX_AGY_THIRD, "codex@codex, agy@agy, third@third")
        result = self.review(root, FakeRunner({"agy": sd_review.Completed(3, "", "Error: model unavailable\n")}))
        self.assertEqual(result["reviewed_by"], ["codex", "third"], result["outcomes"])
        agy = next(row for row in result["outcomes"] if row["backend"] == "agy")
        self.assertEqual(agy["status"], sd_review.UNAVAILABLE)
        self.assertIn("(exit 3): Error: model unavailable", agy["detail"])
