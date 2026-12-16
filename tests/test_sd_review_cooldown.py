"""sd:13613: a reader whose recent answers were unusable sits out a cooldown, then is tried again."""

from __future__ import annotations

import contextlib
import io
import pathlib
from datetime import datetime, timedelta, timezone
from unittest import mock

from tests.test_sd_review import FakeRunner, sd_review
from tests.test_sd_review_fallbacks import ReviewRunFixture
from tests.test_sd_review_parallel import THREE_READERS, ParallelFixture, review_session

UNTIL = "2099-01-01T00:00:00+00:00"


class CooldownOrderTests(ReviewRunFixture):
    reviewing_depth = 1

    def review(self, root: pathlib.Path, runner: FakeRunner, cooling: dict[str, str], **options):
        with mock.patch.object(sd_review, "provider_cooling", return_value=cooling) as read:
            result = self.run_review(root, runner, **options)
        return result, read

    def test_a_cooling_reader_falls_behind_a_ready_one(self) -> None:
        root = self.prepare()
        result, _ = self.review(root, FakeRunner(), {"codex": UNTIL})
        self.assertEqual([row["backend"] for row in result["outcomes"]], ["second"])
        self.assertEqual((result["fallback_candidates"], result["cooling"]), (["codex"], {"codex": UNTIL}))

    def test_a_cooling_reader_still_answers_when_the_ready_one_fails(self) -> None:
        root = self.prepare()
        result, _ = self.review(root, FakeRunner({"second": sd_review.Completed(1, "", "failed")}), {"codex": UNTIL})
        self.assertEqual([row["backend"] for row in result["outcomes"]], ["second", "codex"])
        self.assertEqual(result["reviewed_by"], ["codex"])

    def test_when_every_ready_reader_is_cooling_the_order_stands(self) -> None:
        root = self.prepare()
        result, _ = self.review(root, FakeRunner(), {"codex": UNTIL, "second": UNTIL})
        self.assertEqual([row["backend"] for row in result["outcomes"]], ["codex"])

    def test_the_text_report_names_the_cooling_reader_in_local_time(self) -> None:
        root = self.prepare()
        result, _ = self.review(root, FakeRunner(), {"codex": UNTIL}, explain=True)
        out = io.StringIO()
        sd_review.render(result, out)
        local = datetime.fromisoformat(UNTIL).astimezone().strftime("%H:%M %Z")
        self.assertIn(f"cooling     codex until {local}", out.getvalue())

    def test_a_direct_pick_reads_no_cooldown(self) -> None:
        root = self.prepare()
        result, read = self.review(root, FakeRunner(), {"codex": UNTIL}, provider="codex")
        self.assertEqual([row["backend"] for row in result["outcomes"]], ["codex"])
        read.assert_not_called()


class CooldownKeepsTheDepthTests(ReviewRunFixture):
    """Review round 1: a cooldown reorders readers; it never cuts the asked depth, so a held blocker or a deep tier
    still gets both readers' verification."""

    reviewing_depth = 2
    review = CooldownOrderTests.review

    def test_two_asked_readers_both_read_when_one_is_cooling(self) -> None:
        root = self.prepare()
        result, _ = self.review(root, FakeRunner(), {"codex": UNTIL})
        self.assertEqual((result["requested_reviews"], result["completed_reviews"]), (2, 2))
        self.assertEqual(sorted(row["backend"] for row in result["outcomes"]), ["codex", "second"])
        self.assertEqual(result["providers"], ["second", "codex"])


class OneRankingForOrderAndDepth(ParallelFixture):
    """Review round 2: the order and the depth read one ranking. A ready reader, cooling or not, is ahead of every
    unready one: ready, ready and cooling, unready, unready and cooling. So the plan, the fallbacks and the slots
    never take an unready reader while a ready cooling one waits."""

    CONSENT = "codex@codex, second@second, third@third, fourth@fourth"

    def chain(self) -> pathlib.Path:
        """codex: unready and cooling; second: unready; third: ready and cooling; fourth: ready."""
        root = self.prepare(THREE_READERS, self.CONSENT)
        for name in ("codex", "second"):
            (self.tool_bin / name).unlink()  # not installed: executable_missing
        return root

    def cooled(self, root: pathlib.Path, runner: FakeRunner, **options):
        with mock.patch.object(sd_review, "provider_cooling", return_value={"codex": UNTIL, "third": UNTIL}):
            return self.review(root, runner, **options)

    def started(self, runner: FakeRunner) -> list[str]:
        """The readers a review session started for, in order; the gate's own process is not one."""
        return [call["argv"][0] for call in runner.calls
                if review_session(call["argv"]) and call["argv"][0] in ("codex", "second", "third", "fourth")]

    def test_the_plan_takes_the_ready_cooling_reader_before_an_unready_one(self) -> None:
        root = self.chain()
        for mode in ("explain", "dry_run"):
            with self.subTest(mode=mode):
                planned = self.cooled(root, FakeRunner(), **{mode: True})
                self.assertEqual((planned["requested_reviews"], planned["providers"]), (2, ["fourth", "third"]))
                self.assertEqual(planned["fallback_candidates"], ["second", "codex"])
                self.assertEqual([row["name"] for row in planned["timing"]["candidates"]],
                                 ["fourth", "third", "second", "codex"])

    def test_the_slots_read_both_ready_readers_and_start_no_unready_one(self) -> None:
        runner = FakeRunner()
        result = self.cooled(self.chain(), runner)
        self.assertEqual(sorted(result["reviewed_by"]), ["fourth", "third"])
        self.assertEqual(sorted(self.started(runner)), ["fourth", "third"])

    def test_at_one_reader_a_failed_ready_one_falls_to_the_cooling_ready_one(self) -> None:
        self.one_reader_per_tier(1)
        runner = FakeRunner({"fourth": sd_review.Completed(1, "", "failed")})
        result = self.cooled(self.chain(), runner)
        self.assertEqual((result["providers"], result["reviewed_by"]), (["fourth"], ["third"]))
        self.assertEqual(self.started(runner), ["fourth", "third"])


class CooldownReadTests(ReviewRunFixture):
    def database(self) -> pathlib.Path:
        library = sd_review.sd_lib.import_sd_db().module
        path = self.tmp / "sd.db"
        library.initialise(path)
        now = datetime.now(timezone.utc)
        body = {"passes": [{"report": {"outcomes": [
            {"backend": "codex", "status": "unavailable", "finished": (now - timedelta(minutes=minutes)).isoformat()}
            for minutes in (30, 20, 10)]}}]}
        with contextlib.closing(library.connect(path)) as connection:
            library.writes.record_state(connection, "checkpoint", key="ship:x", body=body)
        return path

    def test_three_unusable_answers_in_the_receipts_cool_the_reader(self) -> None:
        cooling = sd_review.provider_cooling(self.database(), self.environment())
        self.assertEqual(list(cooling), ["codex"])

    def test_a_satellite_lane_reads_the_hubs_cooldowns(self) -> None:
        """sd:14057: the lane passes the default path as `--database`, a plain path with no local file on a
        satellite; only the default path's `HubPath` asks the hub, so its cooldowns were never read."""
        library = sd_review.sd_lib.import_sd_db().module
        real, hub = self.database(), self.tmp / "hub-only" / "sd.db"

        class Remote(type(pathlib.Path())):  # `sd_db.hub.HubPath`'s shape: `exists()` asks the hub
            def exists(self, *, follow_symlinks: bool = True) -> bool:
                return True

        connect = library.connect
        with mock.patch.object(library, "default_path", lambda home=None: Remote(hub)), \
                mock.patch.object(library, "connect", lambda target, **kw: connect(real if target == hub else target, **kw)):
            cooling = sd_review.provider_cooling(pathlib.Path(str(hub)), self.environment())
        self.assertEqual(list(cooling), ["codex"])
        self.assertFalse(hub.exists())

    def test_no_database_cools_nothing_and_creates_none(self) -> None:
        missing = self.tmp / "absent" / "sd.db"
        self.assertEqual(sd_review.provider_cooling(missing, self.environment()), {})
        self.assertFalse(missing.exists())

    def test_an_unreadable_database_says_so_and_cools_nothing(self) -> None:
        broken = self.tmp / "broken.db"
        broken.write_text("not a database")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(sd_review.provider_cooling(broken, self.environment()), {})
        self.assertIn("without the provider cooldown", stderr.getvalue())
