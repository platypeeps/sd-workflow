"""The week's four numbers (requirement 6), and the one seven-day window they and `reporting.metrics` read."""

from __future__ import annotations

import os
import sqlite3
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import paths
from .reads import _now, _parse


@dataclass(frozen=True)
class Number:
    """One of the four weekly numbers, with the inputs it was computed from.

    Criterion 15 asks that the inputs are "visible on hover or in a detail
    view". The dashboard renders the detail view and never the hover, so the
    inputs travel with the number rather than being recomputed by the face.
    """

    key: str
    label: str
    value: float | None
    unit: str
    inputs: tuple[tuple[str, str], ...]


def _week(now: str) -> tuple[str, str]:
    """The 168 hours ending at `now` (sd:16710): the first second in and the first one out, as UTC text with no zone.

    Two dates, both ends in, were eight days. With no zone each bound sorts before every stored spelling of its own
    second (`Z`, `+00:00`, a fraction), so `stamp >= since AND stamp < until` is exact and can use an index."""
    end = (_parse(now) or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(tzinfo=None, microsecond=0)
    return (end - timedelta(days=7)).isoformat(), end.isoformat()


def _git_log(path: Path, since: str, until: str) -> list[str] | None:
    """Commit subjects in a repository's week, or None when its history cannot be read: no checkout, a timeout, a Git
    failure (sd:16712). A repository with no commit yet reads as empty. Git counts its `--until` second in."""
    last = datetime.fromisoformat(until) - timedelta(seconds=1)
    try:
        done = subprocess.run(
            ["git", "-C", str(path), "log", "--no-merges",
             f"--since={since}+00:00", f"--until={last.isoformat()}+00:00", "--format=%s"],
            capture_output=True, text=True, errors="replace", timeout=20, env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return [] if "does not have any commits yet" in done.stderr else None
    return [line for line in done.stdout.splitlines() if line.strip()]


def weekly_numbers(
    connection: sqlite3.Connection, *, now: str | None = None, repo_paths: list[str] | None = None
) -> list[Number]:
    """The four numbers of requirement 6, over items shipped in the week.

    Shipped is `shipped_at` in the week and nothing else: a declined idea, a
    closed report and a finished task reach `done` and are never shipped, so
    they are not in the denominator.
    """
    stamp = _now(now)
    since, until = _week(stamp)
    shipped = list(
        connection.execute(
            "SELECT id, title, shipped_at FROM item "
            " WHERE shipped_at IS NOT NULL AND shipped_at >= ? AND shipped_at < ? "
            " ORDER BY shipped_at ASC, id ASC",
            (since, until),
        ).fetchall()
    )
    ids = [row["id"] for row in shipped]
    count = len(ids)

    usd = None
    if ids:
        marks = ",".join("?" * len(ids))
        usd = connection.execute(
            f"""
            SELECT SUM(cost.usd)
              FROM cost JOIN build ON build.id = cost.build
             WHERE cost.source IN ('run', 'bound')
               AND build.item IN ({marks})
            """,
            ids,
        ).fetchone()[0]

    hours: list[float] = []
    for row in shipped:
        started = connection.execute(
            "SELECT MIN(started) FROM build WHERE item = ? AND started IS NOT NULL",
            (row["id"],),
        ).fetchone()[0]
        first, delivered = _parse(started), _parse(row["shipped_at"])
        if first and delivered and delivered >= first:
            hours.append((delivered - first).total_seconds() / 3600.0)
    hours.sort()
    median = None
    if hours:
        middle = len(hours) // 2
        median = hours[middle] if len(hours) % 2 else (hours[middle - 1] + hours[middle]) / 2

    if repo_paths is None:
        repo_paths = [
            row["path"]
            for row in connection.execute("SELECT path FROM repo ORDER BY path").fetchall()
        ]
    logs = {path: _git_log(paths.disk(path), since, until) for path in repo_paths}
    unread = [path for path, log in logs.items() if log is None]
    subjects = [(path, subject) for path, log in logs.items() for subject in log or ()]
    reverts = [pair for pair in subjects if pair[1].startswith("Revert")]
    # With no history read, a count of 0 is no evidence of none (sd:16712).
    readable = len(logs) > len(unread)
    coverage = (("repositories read", f"{len(logs) - len(unread)} of {len(logs)}"),
                *([("not read", ", ".join(unread))] if unread else []))

    return [
        Number(
            key="cost_per_shipped",
            label="cost per shipped item",
            value=(usd / count) if count and usd is not None else None,
            unit="usd",
            inputs=(
                ("shipped items", str(count)),
                ("run and bound cost", f"{usd:.2f}" if usd is not None else "not recorded"),
                ("meter rows", "excluded"),
                ("week", f"{since[:16]} to {until[:16]}".replace("T", " ") + " UTC"),
            ),
        ),
        Number(
            key="commits_per_shipped",
            label="framework commits per shipped item",
            value=(len(subjects) / count) if count and readable else None,
            unit="commits",
            inputs=(
                ("commits", str(len(subjects))),
                *coverage,
                ("shipped items", str(count)),
            ),
        ),
        Number(
            key="build_to_merge",
            label="build to merge",
            value=median,
            unit="hours",
            inputs=(
                ("items with a build", str(len(hours))),
                ("statistic", "median"),
            ),
        ),
        Number(
            key="reverts",
            label="reverts",
            value=float(len(reverts)) if readable else None,
            unit="commits",
            inputs=(*coverage, *(reverts[:20] or ([("commits whose subject starts with Revert", "none")] if readable else []))),
        ),
    ]
