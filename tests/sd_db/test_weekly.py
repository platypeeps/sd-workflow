"""`sd_db.weekly`: the week's four numbers and the window they share with `reporting.metrics`."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sd_db import connect, create_item, reporting, weekly
from sd_db.migrate import initialise
from sd_db.writes import create_build, record_state

from .support import repository


def stamp(at: datetime) -> str:
    return at.isoformat(timespec="seconds")


class Weekly(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.tmp = Path(scratch.name)
        initialise(self.tmp / "sd.db")
        self.db = connect(self.tmp / "sd.db")
        self.addCleanup(self.db.close)

    def commit(self, root: Path, subject: str, at: datetime) -> None:
        subprocess.run(["git", "-C", str(root), "commit", "-q", "--allow-empty", "-m", subject], check=True, capture_output=True,
                       env={**os.environ, "GIT_COMMITTER_DATE": stamp(at), "GIT_AUTHOR_DATE": stamp(at)})

    def numbers(self, now: str, *roots: Path) -> dict[str, weekly.Number]:
        return {row.key: row for row in weekly.weekly_numbers(self.db, now=now, repo_paths=[str(root) for root in roots])}


class TheWindow(Weekly):
    """sd:16710: seven days are 168 hours, the first second in and the last out, for the database and for Git."""

    def test_an_event_counts_from_the_first_second_to_before_the_last(self):
        for now in ("2027-01-01T00:22:00Z", "2027-01-01T00:22:00+00:00", "2026-12-31T17:22:00-07:00", "2027-01-01T00:00:00Z",
                    "2026-12-31T23:59:59Z", "2026-03-04T00:00:01Z"):
            with self.subTest(now=now):
                self.db.execute("SAVEPOINT week")
                end = datetime.fromisoformat(now).astimezone(timezone.utc)
                root = repository(self.tmp / str(abs(hash(now))))
                start, second = end - timedelta(days=7), timedelta(seconds=1)
                for name, at in (("before", start - second), ("first", start), ("last", end - second), ("after", end)):
                    item = create_item(self.db, kind="task", title=name)
                    self.db.execute("UPDATE item SET status = 'done', shipped_at = ? WHERE id = ?", (stamp(at), item))
                    build = create_build(self.db, item=item, role="reviewer", status="done", lane="parallel")
                    self.db.execute("UPDATE build SET ended = ? WHERE id = ?", (stamp(at), build))
                    record_state(self.db, "checkpoint", key="operator-action", body={"action": name})
                    self.db.execute("UPDATE state SET timestamp = ? WHERE id = (SELECT MAX(id) FROM state)", (stamp(at),))
                    self.commit(root, f"Revert {name}", at)
                found, seen = self.numbers(now, root), reporting.metrics(self.db, now=now)
                self.assertEqual([subject for _path, subject in found["reverts"].inputs if subject.startswith("Revert")],
                                 ["Revert last", "Revert first"])
                self.assertEqual(dict(found["commits_per_shipped"].inputs)["shipped items"], "2")
                self.assertEqual([seen[key] for key in ("recorded_requests", "finished_review_attempts", "recorded_deliveries")],
                                 [2, 2, 2])
                self.assertEqual([datetime.fromisoformat(seen[key]) for key in ("since", "until")], [start, end])
                self.assertEqual(dict(found["cost_per_shipped"].inputs)["week"],
                                 f"{start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M} UTC")
                self.db.execute("ROLLBACK TO week")


if __name__ == "__main__":
    unittest.main()
