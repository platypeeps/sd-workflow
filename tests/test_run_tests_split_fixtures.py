"""A module `run-tests.py` splits by test id may not hold a fixture that runs once.

`SPLIT_MODULES` in `.github/scripts/run-tests.py` names the modules the runner
splits into shards by test id. A split runs a class or module fixture once per
shard that holds one of its tests: with three workers a `setUpClass` ran three
times (review of #913, N2). The runner used to state that the listed modules
have no such fixture; it now checks every module it is about to split and stops
the run, naming the fixture, when one has any.

The harness derives its root from `__file__`, so a copy under a throwaway
`<root>/.github/scripts/` runs against the fixture modules written here. They
take the real split names, which is the only way into the split path.
"""

from __future__ import annotations

import fcntl
import json
import os
import pathlib
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
HARNESS = REPO_ROOT / ".github/scripts/run-tests.py"

# Dropped from the fixture run. `PYTHONPATH` would point the copy below at the
# outer run's path; `TEST_CHANGED_FILES` is the changed-files fast path
# (sd:10 criterion 16), which `make check CHANGED=...` exports to this process
# and which that copy reads. It is inert only while this harness copies
# `run-tests.py` alone and not `select-tests.py`, so an outer narrowed run
# would start narrowing its own nested runs the day a fixture copies
# `.github/scripts` whole. Drop it, and `CHANGED` with it. `SD_GATE_POOL_SIZE`
# is the outer gate's cap (sd:2607), which would set a fixture's worker count.
DROPPED_FROM_FIXTURES = ("PYTHONPATH", "TEST_CHANGED_FILES", "CHANGED", "SD_GATE_POOL_SIZE")


def fixture_env(**overrides: str) -> dict[str, str]:
    """The ambient environment minus everything the outer gate run exports."""
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith(("COVERAGE_", "SD_COVERAGE_"))
                   and key not in DROPPED_FROM_FIXTURES}
    environment.update(overrides)
    return environment

COVERAGERC = """[run]
include =
    bin/nothing.py
parallel = True
"""

PLAIN = """import unittest


class Plain(unittest.TestCase):
    def setUp(self):
        self.ready = True

    def test_one(self):
        self.assertTrue(self.ready)

    def test_two(self):
        self.assertTrue(self.ready)
"""

FOUR_TESTS = PLAIN + """
    def test_three(self):
        self.assertTrue(self.ready)

    def test_four(self):
        self.assertTrue(self.ready)
"""

CLASS_FIXTURE = """import os
import pathlib
import unittest


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with pathlib.Path(os.environ["FIXTURE_COUNTER"]).open("a") as counter:
            counter.write("x")


class Inherits(Base):
    def test_one(self):
        pass

    def test_two(self):
        pass
"""

MODULE_FIXTURE = """import unittest


def setUpModule():
    pass


class WithModuleFixture(unittest.TestCase):
    def test_one(self):
        pass

    def test_two(self):
        pass
"""

LOAD_TESTS_ELSEWHERE = """import unittest

from tests.test_sd_ship import Plain


def load_tests(loader, standard_tests, pattern):
    return loader.loadTestsFromTestCase(Plain)
"""

# A shard that takes two seconds and leaves when it began and ended, to count how many ran at once.
SLOW_SHARD = """import os
import pathlib
import time
import unittest


class Slow(unittest.TestCase):
    def test_slow(self):
        began = time.time()
        time.sleep(2)
        pathlib.Path(os.environ["FIXTURE_MARKS"], __name__).write_text(f"{began} {time.time()}")
"""

# Prints the `git` a shard finds first on PATH, through any link (sd:3179).
GIT_PROBE = """import os
import shutil
import unittest


class Probe(unittest.TestCase):
    def test_git(self):
        found = shutil.which("git")
        share = os.path.join(os.path.dirname(os.path.dirname(found)), "share")
        print(f"shard git={os.path.realpath(found)}")
        print(f"shard share={os.path.realpath(share)}")
"""

# Prints the niceness the shard runs at, so a test can compare it with its own.
# `getpriority` reads it; `os.nice(0)` raises EPERM on macOS at niceness 20,
# which a nested run reaches under an outer gate's `nice -n 10`.
NICENESS_PROBE = """import os
import unittest


class Probe(unittest.TestCase):
    def test_niceness(self):
        print(f"shard niceness={os.getpriority(os.PRIO_PROCESS, 0)}")
"""

# Prints what a shard's children inherit of the coverage hook: the config the
# hook reads, and whether the hook's folder is on `PYTHONPATH`.
ENVIRONMENT_PROBE = """import os
import unittest


class Probe(unittest.TestCase):
    def test_environment(self):
        hook = os.path.join(os.getcwd(), "tests", "coverage_sitecustomize")
        found = (os.environ.get("SD_COVERAGE_PROCESS_START"),
                 hook in os.environ.get("PYTHONPATH", "").split(os.pathsep))
        print(f"shard env={found!r}", flush=True)
"""

#: The header and footer `run-tests.py` writes on stderr around a run (sd:1407, sd:2080).
START_LINE = r"run-tests: start head=(\S+) dirty=\S+ content=(\S+) pid=(\d+) at=\S+"
END_LINE = r"run-tests: end head=(\S+) content=(\S+) pid=(\d+) exit=\d+ at=\S+"

#: A shard that edits the fixture's tracked file while the run is under way.
EDITS_MID_RUN = PLAIN + """
    def test_three(self):
        import os
        import pathlib
        notes = pathlib.Path(os.environ["FIXTURE_COUNTER"]).parent / "notes.txt"
        notes.write_text("edited mid-run\\n")
"""

SPLIT_NAMES =("test_sd_ship", "test_sd_ship_dispositions", "test_sd_ship_disposition_guards")


class SplitModuleFixtures(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = pathlib.Path(scratch.name).resolve()
        scripts = self.root / ".github/scripts"
        scripts.mkdir(parents=True)
        shutil.copy2(HARNESS, scripts / "run-tests.py")
        (self.root / "tests").mkdir()
        (self.root / ".coveragerc").write_text(COVERAGERC)
        self.counter = self.root / "setupclass-runs"
        self.programs = self.root / "programs"
        self.programs.mkdir()
        getconf = self.programs / "getconf"
        getconf.write_text('#!/bin/sh\nprintf "%s\\n" "${FIXTURE_CORES:-4}"\n')
        getconf.chmod(0o755)

    def run_harness(self, *, workers="2", environment=None, **modules: str) -> subprocess.CompletedProcess:
        for name in SPLIT_NAMES:
            (self.root / "tests" / f"{name}.py").write_text(modules.get(name, PLAIN))
        env = fixture_env(
            PYTHON_BIN=sys.executable,
            FIXTURE_COUNTER=str(self.counter),
            PYTHONDONTWRITEBYTECODE="1",
            CI="",
            GITHUB_ACTIONS="",
            PATH=str(self.programs) + os.pathsep + os.environ["PATH"],
        )
        env.pop("TEST_WORKERS", None)
        if workers is not None:
            env["TEST_WORKERS"] = workers
        env.update(environment or {})
        return subprocess.run([sys.executable, str(self.root / ".github/scripts/run-tests.py")], cwd=self.root,
                              env=env, text=True, capture_output=True, timeout=300)

    def test_ci_uses_all_cores_and_local_uses_half(self) -> None:
        """sd:1955, sd:11819. No cap reads as two gates at five eighths of half the cores each."""
        for environment, workers in (({}, 2), ({"FIXTURE_CORES": "5"}, 2), ({"FIXTURE_CORES": "16"}, 5),
                                     ({"CI": "1"}, 4), ({"GITHUB_ACTIONS": "true"}, 4)):
            with self.subTest(environment=environment):
                result = self.run_harness(workers=None, environment=environment)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"test runner: workers={workers} ", result.stdout)

    def test_local_workers_follow_the_gate_cap_so_the_pool_holds_the_cores(self) -> None:
        """sd:2607, sd:6823: the cap a holder names, else this run's own, sets the workers; CI and an explicit count win.

        sd:11819: five eighths of the CPUs over the cap, rounded up: two 8-worker gates read a load5 of 48 on 16 CPUs."""
        for environment, workers in (({"FIXTURE_CORES": "16", "SD_GATE_POOL_SIZE": "4", "SD_GATE_SLOTS": "0"}, 3),
                                     ({"FIXTURE_CORES": "16", "SD_GATE_POOL_SIZE": "3", "SD_GATE_SLOTS": "0"}, 4),
                                     ({"FIXTURE_CORES": "16", "SD_GATE_POOL_SIZE": "2", "SD_GATE_SLOTS": "0"}, 5),
                                     ({"FIXTURE_CORES": "16", "SD_GATE_POOL_SIZE": "8", "SD_GATE_SLOTS": "0"}, 2),
                                     ({"FIXTURE_CORES": "16", "SD_GATE_POOL_SIZE": "1", "SD_GATE_SLOTS": "0"}, 10),
                                     ({"FIXTURE_CORES": "16", "SD_GATE_POOL_SIZE": "64", "SD_GATE_SLOTS": "0"}, 1),
                                     ({"FIXTURE_CORES": "16", "SD_GATE_POOL_SIZE": "0", "SD_GATE_SLOTS": "0"}, 5),
                                     ({"FIXTURE_CORES": "16", "SD_GATE_POOL_SIZE": "4", "CI": "1"}, 16)):
            with self.subTest(environment=environment):
                result = self.run_harness(workers=None, environment=environment)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"test runner: workers={workers} ", result.stdout)

    def test_local_workers_read_sd_gate_workers(self) -> None:
        """sd:9925: a set `sd.gate_workers` overrides the slot rule; a bad value warns and keeps it; CI and
        TEST_WORKERS win. Build review round 7: unset keeps the slot rule, so eight gates on 16 cores stay at 16."""
        (self.root / "lib/sd_pack").mkdir(parents=True)
        shutil.copy2(REPO_ROOT / "lib/sd_pack/sd_gate_slots.py", self.root / "lib/sd_pack/sd_gate_slots.py")
        config = self.root / "config/sd-ai-command-pack/config.json"
        config.parent.mkdir(parents=True)
        capped = {"FIXTURE_CORES": "16", "SD_GATE_POOL_SIZE": "8", "SD_GATE_SLOTS": "0"}
        for value, workers, environment in ((None, "2", capped), ("3", "3", {}), ("12", "12", capped),
                                            ("0", "2", capped), ("many", "2", {}), ("3", "4", {"CI": "1"}),
                                            ("3", "2", {"TEST_WORKERS": "2"})):
            config.write_text(json.dumps({"config": {"sd": {} if value is None else {"gate_workers": value}}}))
            with self.subTest(value=value, environment=environment):
                environment = dict(environment)
                result = self.run_harness(workers=environment.pop("TEST_WORKERS", None),
                                          environment={"XDG_CONFIG_HOME": str(self.root / "config"),
                                                       "SD_GATE_SLOTS_DIR": str(self.root / "slots"), **environment})
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"test runner: workers={workers} ", result.stdout)
                if value in ("0", "many"):
                    self.assertIn("sd.gate_workers", result.stderr)

    def test_a_lone_gate_takes_the_free_slots_share_and_no_more_than_five_eighths(self) -> None:
        """pack sd:15860: one gate ran 5 shards at once on 16 CPUs whether or not another gate ran. The choice,
        as the two pure functions that make it."""
        harness = runpy.run_path(str(HARNESS))
        lone, limit = harness["lone_workers"], harness["shard_limit"]
        for share, pool, cores, expected in ((5, 3, 16, 10),   # this machine: sd.gate_workers 5, three slots
                                             (4, 3, 16, 10),   # the slot rule's share of three slots
                                             (3, 4, 16, 10), (5, 2, 16, 10),
                                             (10, 1, 16, 10),  # one slot: its share is the whole already
                                             (2, 2, 16, 4),    # a share set low by hand: the slots' sum, no more
                                             (12, 3, 16, 12),  # a share set past five eighths is kept
                                             (1, 64, 16, 10), (2, 3, 4, 3), (1, 2, 1, 1)):
            with self.subTest(share=share, pool=pool, cores=cores):
                self.assertEqual(lone(share, pool, cores), expected)
        for gates, expected in ((0, 10), (1, 10),  # no gate, or this run's own
                                (2, 5), (3, 5),    # another gate holds a slot or waits for one
                                (None, 5)):        # the helper gave no count
            with self.subTest(gates=gates):
                self.assertEqual(limit(5, 10, gates), expected)

    def peak(self, where: pathlib.Path, pool: str = "3", share: int = 4) -> tuple[int, str]:
        """The most shards a fixture run of six slow modules ran at once on 16 CPUs, and its stderr: under a
        holder's cap of `pool` slots, or under no gate's slot where `pool` is empty."""
        (self.root / "lib/sd_pack").mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / "lib/sd_pack/sd_gate_slots.py", self.root / "lib/sd_pack/sd_gate_slots.py")
        marks = self.root / "marks"
        shutil.rmtree(marks, ignore_errors=True)
        marks.mkdir()
        for number in range(6):
            (self.root / "tests" / f"test_slow_{number}.py").write_text(SLOW_SHARD)
        result = self.run_harness(workers=None, environment={
            "FIXTURE_CORES": "16", "SD_GATE_POOL_SIZE": pool, "SD_GATE_SLOTS": "0", "FIXTURE_MARKS": str(marks),
            "SD_GATE_SLOTS_DIR": str(where), "XDG_CONFIG_HOME": str(self.root / "config")})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"test runner: workers={share} ", result.stdout, "the share, which the plan splits by")
        spans = sorted(tuple(map(float, mark.read_text().split())) for mark in marks.iterdir())
        self.assertEqual(len(spans), 6, result.stdout + result.stderr)
        return max(sum(1 for start, end in spans if start <= moment < end) for moment, _ in spans), result.stderr

    def test_a_gate_alone_runs_more_shards_at_once_and_a_second_gate_keeps_it_at_its_share(self) -> None:
        """pack sd:15860: with three slots on 16 CPUs a gate's share is 4 shards. While it holds the only
        taken slot it runs up to 10; while another gate holds one too, 4 as before."""
        where = self.root / "slots"
        where.mkdir()
        handles = [open(where / f"slot.{number}.lock", "a") for number in (1, 2, 3)]
        self.addCleanup(lambda: [handle.close() for handle in handles])
        fcntl.flock(handles[0], fcntl.LOCK_EX | fcntl.LOCK_NB)  # the holder this run is under
        alone, said = self.peak(where)
        self.assertGreater(alone, 4, said)
        self.assertIn("no other gate holds a slot: up to 10 shards at once", said)
        fcntl.flock(handles[1], fcntl.LOCK_EX | fcntl.LOCK_NB)  # a second gate
        beside, said = self.peak(where)
        self.assertLessEqual(beside, 4, said)
        self.assertNotIn("no other gate", said)
        # Under no gate's slot, as with the cap lifted by hand, nothing says who else runs: the share of a
        # cap of two, as before, though no slot is held here at all.
        for handle in handles:
            fcntl.flock(handle, fcntl.LOCK_UN)
        unheld, said = self.peak(where, pool="", share=5)
        self.assertLessEqual(unheld, 5, said)
        self.assertNotIn("no other gate", said)

    def test_a_failing_worker_helper_keeps_the_slot_rule(self) -> None:
        """Build review round 7: the helper failing reads the slot rule, not a fixed count."""
        (self.root / "lib/sd_pack").mkdir(parents=True)
        (self.root / "lib/sd_pack/sd_gate_slots.py").write_text("raise SystemExit(1)\n")
        result = self.run_harness(workers=None, environment={"FIXTURE_CORES": "16", "SD_GATE_POOL_SIZE": "8",
                                                             "SD_GATE_SLOTS": "0"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("test runner: workers=2 ", result.stdout)

    def test_shards_skip_the_xcrun_trampoline_for_the_git_it_would_start(self) -> None:
        """sd:3179. `/usr/bin/git` starts xcrun, then the git xcrun names; shards start that git directly.

        A failed `xcrun`, or a `git` on PATH that is not the trampoline, leaves PATH as it was.
        The link's prefix mirrors the real one: a bare link left git without its templates.
        """
        direct = self.root / "developer" / "usr" / "bin" / "git"
        direct.parent.mkdir(parents=True)
        (direct.parent.parent / "share").mkdir()
        direct.write_text('#!/bin/sh\nexec /usr/bin/git "$@"\n')
        direct.chmod(0o755)
        xcrun, git = self.programs / "xcrun", self.programs / "git"
        own = '#!/bin/sh\nexec /usr/bin/git "$@"\n'
        for answer, path_git, expected in ((f'printf "%s\\n" "{direct}"', None, direct),
                                           ("exit 1", None, pathlib.Path("/usr/bin/git")),
                                           (f'printf "%s\\n" "{direct}"', own, git)):
            with self.subTest(xcrun=answer, own_git=path_git is not None):
                git.unlink(missing_ok=True)
                if path_git is None:
                    git.symlink_to("/usr/bin/git")
                else:
                    git.write_text(path_git)
                    git.chmod(0o755)
                xcrun.write_text(f"#!/bin/sh\n{answer}\n")
                xcrun.chmod(0o755)
                result = self.run_harness(test_sd_ship=GIT_PROBE)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"shard git={expected}\n", result.stdout)
                if expected == direct:
                    # git reads its templates and helpers off the folder above its `bin`.
                    self.assertIn(f"shard share={direct.parent.parent / 'share'}\n", result.stdout)

    def test_local_shards_run_below_the_launcher_priority_and_ci_shards_do_not(self) -> None:
        """sd:1955. A local gate yields the CPU to the runner daemon and the sessions."""
        launcher = os.getpriority(os.PRIO_PROCESS, 0)
        for environment, lowered in (({}, True), ({"CI": "1"}, False)):
            with self.subTest(environment=environment):
                result = self.run_harness(environment=environment, test_sd_ship=NICENESS_PROBE)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                shard = int(re.search(r"^shard niceness=(-?\d+)$", result.stdout, re.MULTILINE).group(1))
                if lowered:
                    self.assertGreater(shard, launcher, result.stdout)
                else:
                    self.assertEqual(shard, launcher, result.stdout)

    def test_explicit_worker_limit_is_preserved_in_ci(self) -> None:
        result = self.run_harness(workers="2", environment={"CI": "true"},
                                  **dict.fromkeys(SPLIT_NAMES, FOUR_TESTS))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(re.findall(r"^Ran 2 tests", result.stdout, re.MULTILINE)), 6, result.stdout)

    def test_single_or_zero_reported_cores_still_get_one_worker(self) -> None:
        for cores, ci in (("0", "1"), ("1", "1"), ("0", ""), ("1", "")):
            with self.subTest(cores=cores, ci=ci):
                result = self.run_harness(workers=None, environment={"CI": ci, "FIXTURE_CORES": cores})
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(len(re.findall(r"^Ran 2 tests", result.stdout, re.MULTILINE)), 3, result.stdout)

    def test_invalid_explicit_worker_limit_refuses_before_tests(self) -> None:
        for workers in ("0", "many"):
            with self.subTest(workers=workers):
                result = self.run_harness(workers=workers)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("TEST_WORKERS must be a positive integer", result.stderr)
                self.assertFalse((self.root / "unittest-output.log").exists())

    def test_split_modules_without_fixtures_are_split(self) -> None:
        result = self.run_harness()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        # Two tests in each of three modules, two shards each.
        self.assertEqual(len(re.findall(r"^Ran 1 test", result.stdout, re.MULTILINE)), 6, result.stdout)
        self.assertIn("test runner: workers=2 shards=6", result.stdout)
        summaries = re.findall(r"^shard (\S+): (\d+)s exit=(\d+)$", result.stdout, re.MULTILINE)
        self.assertEqual({name for name, _, _ in summaries},
                         {f"tests.{name}.part{part}of2" for name in SPLIT_NAMES for part in (1, 2)})
        self.assertEqual([status for _, _, status in summaries], ["0"] * 6)

    def test_a_capped_module_splits_past_the_worker_count(self) -> None:
        """sd:13238. Five parts of tests.test_sd_ship ran 936-1176 s each, one per worker.

        A number in SPLIT_MODULES caps a part at that many test ids, so the module takes as many
        parts as that needs, more than the workers; the queue runs them as workers free up.
        """
        cap = runpy.run_path(str(HARNESS))["SPLIT_MODULES"]["tests.test_sd_ship"]
        self.assertLessEqual(cap, 36, "about 8 s a test: a cap over 36 lets a part pass 300 s")
        tests = "".join(f"\n    def test_extra_{index}(self):\n        pass\n" for index in range(2 * cap + 1))
        result = self.run_harness(workers="1", test_sd_ship=PLAIN + tests)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        counts = dict(re.findall(r"(?m)^shard tests\.test_sd_ship\.(part\d+of\d+): start\n.*?^Ran (\d+) tests?",
                                 result.stdout, re.DOTALL))
        self.assertEqual(sorted(counts), ["part1of3", "part2of3", "part3of3"], result.stdout)
        self.assertEqual(sum(map(int, counts.values())), 2 * cap + 3)
        self.assertTrue(all(int(count) <= cap for count in counts.values()), counts)
        # An uncapped module keeps one part per worker.
        self.assertRegex(result.stdout, r"(?m)^shard tests\.test_sd_ship_dispositions\.part1of1: \d+s exit=0$")

    def test_the_run_ends_with_its_ten_slowest_shards_and_tests(self) -> None:
        """sd:3487, sd:13610. The gate's own log says which shards and which tests dominate, slowest
        first, indented so no `^shard` parse reads them as a shard's own end line.

        Under load a plain shard measured slower than the 2 s sleep and came first (sd:5789),
        so `test_extra_0` sleeps 3 s to stand for it: the check is the order, not which shard leads.
        """
        for index in range(9):
            (self.root / "tests" / f"test_extra_{index}.py").write_text(PLAIN)
        sleeper = "import time\nimport unittest\n\n\nclass Slow(unittest.TestCase):\n    def test_sleeps(self):\n"
        (self.root / "tests" / "test_extra_0.py").write_text(sleeper + "        time.sleep(3)\n")
        (self.root / "tests" / "test_slow.py").write_text(sleeper + "        time.sleep(2)\n")
        result = self.run_harness()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("test runner: workers=2 shards=16", result.stdout)
        self.assertIn("\nslowest shards:\n", result.stdout)
        shards, _, tests = result.stdout.rsplit("\nslowest shards:\n", 1)[1].partition("\n\nslowest tests:\n")
        named = [re.fullmatch(r"  (\d+\.\d)s (\S+)", line) for line in tests.splitlines()]
        self.assertEqual((len(named), all(named)), (10, True), tests)
        # Under load another test may outlast the sleeps, so the order is the check, not which one leads.
        self.assertEqual([float(row[1]) for row in named], sorted((float(row[1]) for row in named), reverse=True))
        self.assertLessEqual({"tests.test_extra_0.Slow.test_sleeps", "tests.test_slow.Slow.test_sleeps"},
                             {row[2] for row in named}, tests)
        tail = shards.splitlines()
        timed = [re.fullmatch(r"  shard (\S+): (\d+)s exit=(\d+)", line) for line in tail]
        self.assertTrue(all(timed), tail)
        self.assertEqual(len(timed), 10, tail)
        found = {match.group(1): int(match.group(2)) for match in timed if match}
        self.assertGreaterEqual(found.get("tests.test_slow", 0), 2, tail)
        seconds = [int(match.group(2)) for match in timed if match]
        self.assertEqual(seconds, sorted(seconds, reverse=True), tail)

    def test_the_sd_db_suite_runs_as_shards_of_its_own(self) -> None:
        """sd:3323: `tests/sd_db/`, the library's suite, runs in `make test` beside `tests/test_*.py`."""
        library = self.root / "tests" / "sd_db"
        library.mkdir()
        (library / "__init__.py").write_text("")
        (library / "test_store.py").write_text(PLAIN)
        result = self.run_harness()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("test runner: workers=2 shards=7", result.stdout)
        self.assertRegex(result.stdout, r"(?m)^shard tests\.sd_db\.test_store: \d+s exit=0$")

    def test_sd_db_shards_start_no_subprocess_coverage(self) -> None:
        """sd:3323: the coverage hook reached the `sd_db` suite's stubs, and a stub's
        `python3` without coverage wrote its warning into the stderr a test compares."""
        library = self.root / "tests" / "sd_db"
        library.mkdir()
        (library / "__init__.py").write_text("")
        (library / "test_store.py").write_text(ENVIRONMENT_PROBE)
        result = self.run_harness(test_sd_ship=ENVIRONMENT_PROBE)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        probes = dict(re.findall(r"(?m)^shard (\S+): start\nshard env=(.*)$", result.stdout))
        self.assertEqual(probes["tests.sd_db.test_store"], repr((None, False)), result.stdout)
        self.assertEqual(probes["tests.test_sd_ship.part1of1"], repr((str(self.root / ".coveragerc"), True)))

    def commit_fixture(self) -> str:
        """Make the fixture root a repository with one tracked `notes.txt`."""
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        (self.root / ".gitignore").write_text("unittest-output.log\n.coverage\n.coverage.*\n__pycache__/\n")
        (self.root / "notes.txt").write_text("zero\n")
        subprocess.run(git + ["init", "-q"], cwd=self.root, check=True)
        subprocess.run(git + ["add", "-A"], cwd=self.root, check=True)
        subprocess.run(git + ["commit", "-qm", "fixture"], cwd=self.root, check=True)
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.root, check=True,
                              capture_output=True, text=True).stdout.strip()

    def ends(self, result: subprocess.CompletedProcess) -> tuple[re.Match, re.Match]:
        """The run's start and end lines from stderr, each found exactly once."""
        starts = [match for line in result.stderr.splitlines() if (match := re.fullmatch(START_LINE, line))]
        ends = [match for line in result.stderr.splitlines() if (match := re.fullmatch(END_LINE, line))]
        self.assertEqual((len(starts), len(ends)), (1, 1), result.stderr)
        return starts[0], ends[0]

    def test_the_log_names_its_tree_and_each_result_its_shard(self) -> None:
        """sd:2080. The start line names the tree by content, the end line
        closes the same run on the same tree, and every `Ran` line sits inside
        its own shard's start and end lines. A `Ran` printed before its
        shard's only label was credited to the shard above it by any
        positional parse."""
        head = self.commit_fixture()
        contents = []
        # Two edits of one already-dirty file: the dirty-path count is the same
        # for both, so only a content fingerprint tells the runs apart.
        for text in ("one\n", "two\n"):
            (self.root / "notes.txt").write_text(text)
            result = self.run_harness()
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            start, end = self.ends(result)
            self.assertEqual((start.group(1), end.group(1)), (head, head))
            # Nothing changed during the run, so it opens and closes on one tree.
            self.assertEqual(end.group(2), start.group(2))
            self.assertEqual(end.group(3), start.group(3))
            contents.append(start.group(2))
        self.assertNotIn("unknown", contents)
        self.assertNotEqual(contents[0], contents[1])
        current, labelled = None, 0
        for line in result.stdout.splitlines():
            if match := re.fullmatch(r"shard (\S+): start", line):
                self.assertIsNone(current, line)
                current = match.group(1)
            elif match := re.fullmatch(r"shard (\S+): \d+s exit=\d+", line):
                self.assertEqual(match.group(1), current, line)
                current, labelled = None, labelled + 1
            elif line.startswith("Ran "):
                self.assertIsNotNone(current, f"{line!r} sits outside any shard")
        self.assertEqual(labelled, 6, result.stdout)

    def test_the_footer_reads_the_tree_after_the_run(self) -> None:
        """sd:2080, Copilot on #1178. Equal fingerprints on an unchanged tree
        cannot tell a footer sampled after the shards from one sampled with
        the header. Here a shard edits a tracked file, so the footer must name
        a different tree from the header -- and the same one the next run
        opens on, which proves it read the tree the shards left behind."""
        self.commit_fixture()
        result = self.run_harness(test_sd_ship=EDITS_MID_RUN)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.root / "notes.txt").read_text(), "edited mid-run\n")
        start, end = self.ends(result)
        self.assertNotEqual(end.group(2), start.group(2), "the footer read the tree the run started on")
        # The same modules again, so the only difference is what the shards did.
        after = self.run_harness(test_sd_ship=EDITS_MID_RUN)
        self.assertEqual(after.returncode, 0, after.stdout + after.stderr)
        self.assertEqual(self.ends(after)[0].group(2), end.group(2))

    def test_an_index_flag_does_not_hide_an_edit_from_the_fingerprint(self) -> None:
        """sd:2080 review. The scratch index starts as a copy of the real one,
        whose assume-unchanged and skip-worktree flags make `git add -A` skip
        a file the tests still read from disk. The fingerprint clears them."""
        self.commit_fixture()
        contents = []
        for flag in ("--assume-unchanged", "--skip-worktree"):
            subprocess.run(["git", "update-index", flag, "notes.txt"], cwd=self.root, check=True)
            for text in (f"{flag} one\n", f"{flag} two\n"):
                (self.root / "notes.txt").write_text(text)
                result = self.run_harness()
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                contents.append(self.ends(result)[0].group(2))
            subprocess.run(["git", "update-index", flag.replace("--", "--no-", 1), "notes.txt"],
                           cwd=self.root, check=True)
        self.assertNotIn("unknown", contents)
        self.assertEqual(len(set(contents)), 4, contents)

    def test_shard_timing_does_not_hide_a_failed_test(self) -> None:
        failing = PLAIN.replace("self.assertTrue(self.ready)", "self.assertFalse(self.ready)")
        result = self.run_harness(test_sd_ship=failing)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("FAILED (failures=1)", result.stdout)
        self.assertRegex(result.stdout, r"shard tests\.test_sd_ship\.part1of2: \d+s exit=1")
        # The failing shard's own block opens and closes with the lines `sd_ship_review` and `sd_gate_fix` match.
        self.assertRegex(result.stdout, r"(?s)\nshard tests\.test_sd_ship\.part1of2: start\n(?:(?!\nshard ).)*"
                                        r"\nFAILED \(failures=1\)\n(?:(?!\nshard ).)*\n\nshard tests\.test_sd_ship\.part1of2: \d+s exit=1\n")
        self.assertEqual((self.root / "unittest-output.log").read_text(), result.stdout)

    def test_an_inherited_set_up_class_is_refused_before_anything_runs(self) -> None:
        result = self.run_harness(test_sd_ship=CLASS_FIXTURE)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("error: tests.test_sd_ship is in SPLIT_MODULES", result.stderr)
        self.assertIn("tests.test_sd_ship.Base.setUpClass", result.stderr)
        self.assertFalse(self.counter.exists(), "a shard ran after the refusal")

    def test_a_set_up_module_is_refused(self) -> None:
        result = self.run_harness(test_sd_ship_disposition_guards=MODULE_FIXTURE)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("error: tests.test_sd_ship_disposition_guards is in SPLIT_MODULES", result.stderr)
        self.assertIn("tests.test_sd_ship_disposition_guards.setUpModule", result.stderr)

    def test_a_load_tests_hook_returning_another_modules_tests_is_refused(self) -> None:
        """The hook's module owns none of the loaded classes; it is checked by name."""
        result = self.run_harness(test_sd_ship_dispositions=LOAD_TESTS_ELSEWHERE)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("tests.test_sd_ship_dispositions.load_tests", result.stderr)


if __name__ == "__main__":
    unittest.main()
