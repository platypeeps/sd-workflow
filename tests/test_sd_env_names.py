"""Every `SD_*` name the pack ships is a known one (sd:13612).

`KNOWN` maps each name to its role in one line: a variable and who reads
it, or a Python name that only looks like one. A new name fails until it is
added here with its reader, so a variable no code reads is seen when it is
written, not years later. A name that leaves the code leaves `KNOWN` too:
the reverse test fails on a stale row. A retired name is a `DENIED` row in
`tests/test_retired.py`, which keeps it out of every live file.

History (`docs/work`, `CHANGELOG.md`) and the tests are out of scope.
"""

# select-tests: always-run

from __future__ import annotations

import pathlib
import re
import sys
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.test_retired import read, tracked  # noqa: E402

#: The shipped tree: every tracked file but history and the tests.
SHIPPED = (".", ":(exclude)docs/work", ":(exclude)CHANGELOG.md", ":(exclude)tests",
           ":(exclude)dashboard/tests")
#: An `SD_` name standing alone, not the tail of a longer one.
NAME = re.compile(r"(?<![A-Za-z0-9_])SD_[A-Z0-9_]*[A-Z0-9]")

GATE = "the local gate's slots and cache (lib/sd_pack/sd_gate_slots.py, sd_gate_cache.py)"
FIXTURE = "a test double's seam in lib/sd_db/testing"
CONSTANT = "a Python name, not a variable"

KNOWN = {
    "SD_10008_LANDED": CONSTANT,
    "SD_AGENT_SESSION": "the session a hook line beats for (bin/sd-session-beat)",
    "SD_AI_COMMAND_PACK": "the prefix of the test runner's variables, in prose",
    "SD_AI_COMMAND_PACK_BASH32": "the bash 3.2 lint's interpreter (.github/scripts/check-bash32-syntax.sh)",
    "SD_AI_COMMAND_PACK_PYTHON": "the test runner's interpreter (.github/scripts/run-tests.sh)",
    "SD_AWS_READ": "the AWS profiles the Health tile reads (dashboard)",
    "SD_BUILD": "the build a runner child belongs to (lib/sd_db/runner_exec.py)",
    "SD_BUILD_RESUME": "a resumed build supervisor's state (lib/sd_db/build_run_dispatch.py)",
    "SD_BUILD_RUN": "the build run a builder child belongs to (lib/sd_db/build_run_dispatch.py)",
    "SD_CHECK_FORK": "the merge base `sd-check --base` hands the Makefile",
    "SD_COMMAND": CONSTANT,
    "SD_COVERAGE_PROCESS_START": "the coverage config a test child reads (.github/scripts/run-tests.sh)",
    "SD_DASHBOARD_PYTHON": "the dashboard's interpreter (dashboard/dashboard.sh)",
    "SD_DB": "a shell name for lib/ in dashboard/dashboard.sh",
    "SD_DB_BACKUP_ROOT": "the backup folder (lib/sd_db/backup.py)",
    "SD_DB_BUILD": CONSTANT,
    "SD_DB_HUB": "a variable the database design rejects, named in a comment (lib/sd_db/database.py)",
    "SD_DOCS_GATE_VERBS": "the docs-gate action's input (actions/docs-gate)",
    "SD_FIXTURE_GITHUB": FIXTURE,
    "SD_FIXTURE_OUTPUT": FIXTURE,
    "SD_FIXTURE_SLUG": FIXTURE,
    "SD_FIXTURE_SPAWNS": FIXTURE,
    "SD_FIXTURE_STATUS": FIXTURE,
    "SD_FIXTURE_STUBS": FIXTURE,
    "SD_FOLLOWED": "the marker a followed command carries (lib/sd_db/follow.py)",
    "SD_GATE_CACHE_DIR": GATE,
    "SD_GATE_CACHE_GB": GATE,
    "SD_GATE_CARGO_TARGETS": GATE,
    "SD_GATE_LOAD_MAX": GATE,
    "SD_GATE_PLACE_KEY": GATE,
    "SD_GATE_POOL_SIZE": GATE,
    "SD_GATE_SETTLE_SECONDS": GATE,
    "SD_GATE_SLOTS": GATE,
    "SD_GATE_SLOTS_DIR": GATE,
    "SD_GATE_SLOT_POLL": GATE,
    "SD_GATE_SPECULATIVE": GATE,
    "SD_HANDOFF_RESTORE": "turns the handoff restore hook off (bin/sd-handoff-restore)",
    "SD_ISSUE_GUARD": "turns the issue guard hook off (bin/sd-issue-guard)",
    "SD_LANE_CHILD": "marks a lane's child process (lib/sd_pack/sd_lane_base.py)",
    "SD_LANE_ROOT": "the lane root before `sd.lane_root` (lib/sd_pack/sd_lane_base.py)",
    "SD_LOCAL_GATE": "marks a run inside the local gate (lib/sd_pack/sd_local_gate.py)",
    "SD_MIRROR_DRY_RUN": "a research publish that writes no mirror (lib/sd_pack/sd_research_publish_base.py)",
    "SD_MIRROR_QUEUE": "the mirror queue file (bin/sd-status)",
    "SD_MIRROR_REQUEUE": "queues changed mirrors again (lib/sd_pack/sd_research_publish_base.py)",
    "SD_NOTE_KINDS": "the note kinds a realm sweep's server may write (dashboard/sd_dashboard/realm_sweep.py)",
    "SD_NOTIFY": "the notify command (lib/sd_pack/sd_db_verbs.py)",
    "SD_NOTION_EXPERIMENTS": "a Notion target read while no setting row holds it (lib/sd_pack/sd_lib.py)",
    "SD_NOTION_EXPERIMENT_TASKS": "a Notion target read while no setting row holds it (lib/sd_pack/sd_lib.py)",
    "SD_NOTION_PRIVATE_FOLDER": "a Notion target read while no setting row holds it (lib/sd_pack/sd_lib.py)",
    "SD_NOTION_TEAM_FOLDER": "a Notion target read while no setting row holds it (lib/sd_pack/sd_lib.py)",
    "SD_PUBLISH_FROM_WORKTREE": "a research publish from a worktree (lib/sd_pack/sd_research_publish_base.py)",
    "SD_REGISTER": "the register source's path (lib/sd_db/sources/register.py)",
    "SD_RELEASE_TAG": "the tag a release deploy hook reads (lib/sd_pack/sd_release.py)",
    "SD_RELEASE_VERSION": "the version a release deploy hook reads (lib/sd_pack/sd_release.py)",
    "SD_REPORT_ATTENTION": "a job report's attention line (dashboard/sd_dashboard/today_reports.py)",
    "SD_REPO_ROOT": "the checkouts root a removal reads (lib/sd_db/removal.py)",
    "SD_RESEARCH_TRIGGER": "what started a research publish (lib/sd_pack/sd_research_publish_base.py)",
    "SD_REVIEW_RAW_DIR": "keeps raw reviewer answers (bin/sd-review)",
    "SD_REVIEW_SCOPE": "the review-route action's input (actions/review-route)",
    "SD_REVIEW_SLOTS": "the review slot cap (lib/sd_pack/sd_review_slots.py)",
    "SD_REVIEW_SLOTS_DIR": "the review slot folder (lib/sd_pack/sd_review_slots.py)",
    "SD_RUN_LOCK_FD": "the lock a spawned dashboard run inherits (dashboard)",
    "SD_SECONDS": CONSTANT,
    "SD_SESSION": "the session `sd jobs` records (lib/sd_db/jobs/cli.py)",
    "SD_SHARD_PID_FILE": "a test shard's pid file (.github/scripts/run-tests.sh)",
    "SD_SKILL_USE": "turns the skill-use hook off (bin/sd-skill-use)",
    "SD_SKIP_HOOKS": "skips the repository's git hooks (hooks/)",
    "SD_SKIP_MIRROR": "a research publish that skips the mirror (lib/sd_pack/sd_research_publish_base.py)",
    "SD_SKIP_RENDER": "a research publish that skips the render (lib/sd_pack, dashboard)",
    "SD_STRING": CONSTANT,
    "SD_TEST_ID": "the test a shard runs, for the gh double's log (.github/scripts/run-tests.sh)",
    "SD_WRITING_DESTINATIONS": "extra writing destinations (lib/sd_db/writing.py)",
}


def shipped_names() -> dict[str, str]:
    """Each `SD_` name in the shipped tree, with the first file that holds it."""
    found: dict[str, str] = {}
    for path, text in sorted(read(tracked(SHIPPED)).items()):
        for name in NAME.findall(text):
            found.setdefault(name, path)
    return found


class SdEnvNames(unittest.TestCase):
    def test_every_shipped_name_is_known(self) -> None:
        unknown = sorted(f"{name} ({path})" for name, path in shipped_names().items() if name not in KNOWN)
        self.assertEqual(unknown, [], "add each to KNOWN with its reader, or delete it")

    def test_every_known_name_is_still_shipped(self) -> None:
        """A stale row is how an allowlist quietly widens."""
        self.assertEqual(sorted(set(KNOWN) - set(shipped_names())), [])

    def test_the_pattern_takes_whole_names_only(self) -> None:
        self.assertEqual(NAME.findall('os.environ["SD_GATE_SLOTS"]; ${SD_SKIP_HOOKS:-0}; JEV_SD_X; '
                                      'f"SD_FIXTURE_OUTPUT_{slot}"'),
                         ["SD_GATE_SLOTS", "SD_SKIP_HOOKS", "SD_FIXTURE_OUTPUT"])


if __name__ == "__main__":
    unittest.main()
