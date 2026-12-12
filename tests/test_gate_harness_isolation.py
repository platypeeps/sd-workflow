"""What one gate run may not do to another one in the same checkout.

Item 522. Three writer lanes lost a round to the same defect on one day, each
concluding independently that a red local gate was their own change. It was
not: `run-tests.sh` opened by running `rm -f .coverage .coverage.*` and
truncating `unittest-output.log` at the repo root, so the names it wrote were
shared and mutable from a run's first second to its last. That is harmless
while a checkout holds one run, and a killed parent is how a checkout comes to
hold two without anyone deciding to. The shell is reparented and keeps going,
and the `coverage run` children outlive it either way -- stopping a clean run
left the script alive with two coverage processes still writing.

Every case here was reproduced against the script before it was fixed, which is
why these are the tests that exist and not others:

* an orphan survived its killed parent with its whole shard tree, and
  appended its own output into the *next* run's `unittest-output.log`, which
  is how one lane's log came to describe tests it had not run;
* a run starting in the checkout deleted a live run's coverage shard two
  seconds after it started, leaving the live run to combine data that was no
  longer there -- the "no data collected" failure over a passing suite;
* a publish that could not write the root reported the tests' own exit status,
  handing the next reader a stale log under a zero exit -- once per destructive
  step, since the three guards are independent;
* a launcher that died while the shard logs were being concatenated, after the
  shards themselves were done, left an orphan that published anyway;
* a signal delivered while the root was being rewritten left it holding the old
  shards deleted and the new ones never moved in.

Neither is provable from reading the script, and neither is cheap to
rediscover: the failure presents as a red gate on the lane's own diff, so the
honest response is to go and investigate the diff. So both are asserted here
against the real harness, run against a throwaway repo root.

These tests spend wall-clock time on purpose. The defect only exists in the
window where two runs overlap, and a test that refuses to wait for that window
cannot see it.
"""

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
HARNESS = REPO_ROOT / ".github/scripts/run-tests.sh"
SITECUSTOMIZE = REPO_ROOT / "tests/coverage_sitecustomize/sitecustomize.py"

# The slow module holds the run open for as long as the overlap needs; the
# padding is what makes `ls -S` schedule it first, as it does in the real repo.
# `HARNESS_FIXTURE_RELEASE` names a file that ends the hold early: a test that
# has seen the overlap it waited for releases the run rather than sleeping out
# the rest of `HARNESS_FIXTURE_SLEEP`, which stays the cap (sd:1615).
SLOW_MODULE = '''import os
import time
import unittest


class Slow(unittest.TestCase):
    def test_slow(self):
        started = os.environ.get("HARNESS_FIXTURE_STARTED")
        if started:
            open(started, "w").close()
        deadline = time.monotonic() + float(os.environ.get("HARNESS_FIXTURE_SLEEP", "12"))
        release = os.environ.get("HARNESS_FIXTURE_RELEASE")
        while time.monotonic() < deadline and not (release and os.path.exists(release)):
            time.sleep(0.05)
        self.assertTrue(True)


# {padding}
'''

FAST_MODULE = """import unittest


class Fast(unittest.TestCase):
    def test_fast(self):
        self.assertTrue(True)
"""

COVERAGERC = """[run]
include =
    tests/*.py
parallel = True
branch = True
"""


PUBLISH_RM_PREFIX = 'rm -f "$REPO_ROOT/.coverage"'
PUBLISH_SENTINEL = ".harness-publishing"
PUBLISH_RELEASE = ".harness-publish-release"


def _widen_publish_window(harness):
    """Hold the publish open, in this copy of the script only, and say so with a sentinel.

    The window between the destructive `rm` and the `mv` that refills the root
    is a few milliseconds, which is too short for a test to aim a signal at: a
    first version of the signal test below polled for that window, never landed
    a signal in it, and reported a pass having tested nothing. Inserting a hold
    changes the width of the window and nothing else -- the same statements run
    in the same order with the same traps installed.

    The hold lasts until the test creates the release file, under a cap of
    `HARNESS_PUBLISH_TENTHS` tenths (default 3000); `0` holds not at all, for a
    run that is not the one under test. It was a fixed two seconds, and the
    test waited 60 s for the run's process tree: under gate load the wait ran
    out before the run reached it (sd:2826). The test now waits on the sentinel,
    which the run writes inside the window, and the hold outlasts any delay
    in the test's own signals. It is counted in tenths because bash runs a trap
    only after its foreground command returns.

    A missing anchor raises rather than no-oping, so a future edit that moves
    the publish block fails this test loudly instead of making it vacuous again.
    """
    lines = harness.read_text().splitlines(keepends=True)
    anchors = [i for i, line in enumerate(lines) if line.startswith(PUBLISH_RM_PREFIX)]
    if len(anchors) != 1:
        raise AssertionError(
            f"expected exactly one publish `rm` line to widen, found {len(anchors)}: "
            "the publish block moved, and this test would otherwise assert nothing"
        )
    hold = (
        f'held=0; while [ ! -e "$REPO_ROOT/{PUBLISH_RELEASE}" ] && '
        '[ "$held" -lt "${HARNESS_PUBLISH_TENTHS:-3000}" ]; do sleep 0.1; held=$((held + 1)); done\n'
    )
    lines.insert(anchors[0] + 1, f': > "$REPO_ROOT/{PUBLISH_SENTINEL}"\n{hold}')
    harness.write_text("".join(lines))


CONCAT_ANCHOR = 'for shard in "${shards[@]}"; do'
CONCAT_SENTINEL = ".harness-assembling"


def _widen_assembly_window(harness):
    """Hold the log-assembly step open, in this copy of the script only.

    Between the shard `wait` and the publish the script concatenates the shard
    logs, and a launcher that dies in there leaves an orphan that goes on to
    write the shared root files -- which is why the watchdog stand-down sits
    after this loop and not before it. That placement had no regression guard:
    moving the stand-down back up left the whole suite green.

    The inserted sentinel is what the test waits on, so the kill lands inside
    the window instead of near it, and a missing anchor raises rather than
    no-oping.

    The hold lasts until the watchdog's TERM ends the run, under a cap of
    two minutes. It was a fixed ten seconds, and under gate load the test's
    poll for the sentinel plus the watchdog's two-second poll outlasted it:
    the run left the window and published before the TERM landed (sd:2632).
    A working watchdog now always lands inside the window, and a broken one
    still reaches the publish at the cap, so the test still fails for it.

    The hold is counted in tenths, not one long `sleep`: bash runs a trap
    only after its foreground command returns, so a watchdog's TERM waited out
    the whole sleep. `HARNESS_ASSEMBLY_TENTHS` shortens it for a run that is
    not the one under test (sd:1615).
    """
    lines = harness.read_text().splitlines(keepends=True)
    anchors = [i for i, line in enumerate(lines) if line.startswith(CONCAT_ANCHOR)]
    if len(anchors) != 1:
        raise AssertionError(
            f"expected exactly one log-assembly loop to widen, found {len(anchors)}: "
            "the assembly step moved, and this test would otherwise assert nothing"
        )
    hold = 'held=0; while [ "$held" -lt "${HARNESS_ASSEMBLY_TENTHS:-1200}" ]; do sleep 0.1; held=$((held + 1)); done\n'
    lines.insert(anchors[0], f': > "$REPO_ROOT/{CONCAT_SENTINEL}"\n{hold}')
    harness.write_text("".join(lines))


def _build_fixture(root, widen_publish=False, widen_assembly=False):
    """A throwaway repo root the real `run-tests.sh` can be run against.

    The harness derives its own root from `BASH_SOURCE`, so a copy of it under
    `<root>/.github/scripts/` measures this fixture and nothing else. The tests
    it discovers are the two written here, not this repository's suite.
    """
    scripts = root / ".github" / "scripts"
    scripts.mkdir(parents=True)
    harness = scripts / "run-tests.sh"
    shutil.copy2(HARNESS, harness)
    (root / "lib" / "sd_pack").mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "lib" / "sd_pack" / "sd_gate_slots.py", root / "lib" / "sd_pack" / "sd_gate_slots.py")
    if widen_publish:
        _widen_publish_window(harness)
    if widen_assembly:
        _widen_assembly_window(harness)

    tests = root / "tests"
    (tests / "coverage_sitecustomize").mkdir(parents=True)
    shutil.copy2(SITECUSTOMIZE, tests / "coverage_sitecustomize" / "sitecustomize.py")
    (tests / "test_aaa_slow.py").write_text(SLOW_MODULE.format(padding="x" * 2000))
    (tests / "test_bb_fast.py").write_text(FAST_MODULE)
    (root / ".coveragerc").write_text(COVERAGERC)
    return harness


# Dropped from every fixture run. `COVERAGE_*`, `SD_COVERAGE_*` and
# `PYTHONPATH` would land the fixture's shards in the outer run's collection
# and point it at the outer config. `TEST_CHANGED_FILES` is the changed-files
# fast path (sd:10 criterion 16): `make check CHANGED=...` exports it to every
# recipe and so to this process, and the copy of `run-tests.sh` below reads it.
# It is inert only while this harness copies `run-tests.sh` alone and not
# `select-tests.py`, because the selector call then fails and the fixture run
# widens to the full fixture suite. The day a fixture copies `.github/scripts`
# whole, an outer narrowed run would narrow its own nested runs. Drop it here
# rather than rely on that, and `CHANGED` with it, so no `make` in the
# environment can reach the copy either.
_DROPPED_FROM_FIXTURES = ("PYTHONPATH", "TEST_CHANGED_FILES", "CHANGED")


def _fixture_env(**overrides):
    """The ambient environment minus everything the outer gate run exports."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("COVERAGE_", "SD_COVERAGE_"))
        and key not in _DROPPED_FROM_FIXTURES
    }
    env["PYTHON_BIN"] = sys.executable
    env["TEST_WORKERS"] = "2"
    env.update(overrides)
    return env


def _process_rows():
    """Every pid `ps` lists, mapped to its parent and its state letter.

    The state is read because a reaped-but-not-collected child still has a row.
    A test that counted those as survivors would report an orphan wherever PID 1
    does not reap promptly -- a container, most of the time -- and the failure
    would look exactly like the defect this module exists to catch.
    """
    proc = subprocess.run(
        ["ps", "-A", "-o", "pid=", "-o", "ppid=", "-o", "state="],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        # A `ps` that failed would otherwise read as an empty process table,
        # which makes every pid look dead and every orphan assertion below pass
        # without having observed anything.
        raise RuntimeError(
            f"ps exited {proc.returncode} and the process table cannot be read: "
            f"{proc.stderr.strip()!r}"
        )
    rows = {}
    for line in proc.stdout.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[0].isdigit() and fields[1].isdigit():
            state = fields[2] if len(fields) >= 3 else ""
            rows[int(fields[0])] = (int(fields[1]), state)
    if not rows:
        raise RuntimeError("ps returned no usable rows; the process table is unreadable")
    return rows


def _parent_map():
    """Every pid `ps` lists, mapped to its parent."""
    return {pid: parent for pid, (parent, _) in _process_rows().items()}


def _descendants(pid):
    """Every live process under `pid`, parent chain walked from `ps`."""
    table = _parent_map()
    children = {}
    for child, parent in table.items():
        children.setdefault(parent, []).append(child)
    found = []
    stack = list(children.get(pid, []))
    while stack:
        current = stack.pop()
        found.append(current)
        stack.extend(children.get(current, []))
    return found


def _alive(pid):
    """Whether `pid` is still running, a zombie row not being running."""
    row = _process_rows().get(pid)
    return row is not None and not row[1].startswith("Z")


def _wait_for(predicate, timeout, interval=0.25):
    """Poll `predicate` until it is truthy or `timeout` seconds pass."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(interval)
    return predicate()


def _shards(root):
    return sorted(path.name for path in root.glob(".coverage.*"))


def _blocks(root):
    """How many `unittest` summaries the published log holds."""
    log = root / "unittest-output.log"
    if not log.exists():
        return 0
    return sum(1 for line in log.read_text().splitlines() if line.startswith("Ran 1 test"))


class OrphanControlTests(unittest.TestCase):
    """A run whose launcher is gone must not outlive it."""

    def test_a_killed_parent_takes_the_whole_shard_tree_with_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _build_fixture(root)
            log = root / "run.log"
            parent = subprocess.Popen(
                ["bash", "-c", 'bash "$0" > "$1" 2>&1', str(script), str(log)],
                # Longer than the wait below on purpose: a shard that simply
                # ran out of work would clear the tree without the fix, and
                # the test would then pass on the defect it exists to catch.
                env=_fixture_env(HARNESS_FIXTURE_SLEEP="120"),
            )
            tree = []
            try:
                # The tree is the script, xargs, a wrapper shell and a coverage
                # process; wait for it rather than assuming a startup time.
                tree = _wait_for(
                    lambda: [
                        pid
                        for pid in _descendants(parent.pid)
                        if len(_descendants(parent.pid)) >= 3
                    ],
                    timeout=60,
                )
                self.assertTrue(tree, log.read_text() if log.exists() else "no tree")

                parent.kill()
                parent.wait(timeout=30)

                cleared = _wait_for(
                    lambda: not [pid for pid in tree if _alive(pid)],
                    timeout=30,
                )
                self.assertTrue(
                    cleared,
                    "the shard tree outlived the process that started it: "
                    f"{[pid for pid in tree if _alive(pid)]}",
                )
            finally:
                if parent.poll() is None:
                    parent.kill()
                    parent.wait(timeout=30)
                for pid in tree:
                    # Resolved from this run's own tree, never a name pattern:
                    # the basename is identical in every worktree on the box.
                    try:
                        os.kill(pid, 9)
                    except OSError:
                        pass


class InFlightIsolationTests(unittest.TestCase):
    """A second run starting must not touch the first run's data."""

    def test_a_second_run_leaves_a_live_runs_results_whole(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _build_fixture(root)
            slow_log = root / "slow.log"
            release = root / "release"
            with open(slow_log, "w", encoding="utf-8") as handle:
                slow = subprocess.Popen(
                    ["bash", str(script)],
                    stdout=handle,
                    stderr=subprocess.STDOUT,
                    env=_fixture_env(HARNESS_FIXTURE_SLEEP="30", HARNESS_FIXTURE_RELEASE=str(release)),
                )
                try:
                    _wait_for(lambda: len(_descendants(slow.pid)) >= 2, timeout=60)

                    fast = subprocess.run(
                        ["bash", str(script)],
                        capture_output=True,
                        text=True,
                        env=_fixture_env(HARNESS_FIXTURE_SLEEP="0"),
                        check=False,
                    )
                    self.assertEqual(fast.returncode, 0, fast.stdout + fast.stderr)
                    self.assertIsNone(
                        slow.poll(),
                        "the long run finished first; the overlap never happened",
                    )
                    # The overlap happened; the long run need not sleep out its cap.
                    release.touch()

                    self.assertEqual(slow.wait(timeout=180), 0, slow_log.read_text())
                finally:
                    if slow.poll() is None:
                        slow.kill()
                        slow.wait(timeout=30)

            # The long run published last, so the repo root must hold its two
            # modules and its two shards -- not a blend of both runs, which is
            # what the pre-fix script produced here (four blocks, three shards).
            self.assertEqual(_blocks(root), 2, (root / "unittest-output.log").read_text())
            self.assertEqual(len(_shards(root)), 2, _shards(root))


class PublishFailureTests(unittest.TestCase):
    """A publish that cannot land must not report the tests' success.

    One case per destructive step, because the guards are independent: a test
    that only breaks the last of them leaves the other two free to lose their
    `|| publish_status=1` in a later edit with the suite still green.

    None of the three depends on file permissions. A suite running as root
    ignores them, and skipping there is not available either -- `make test`
    fails the gate on any skipped test -- so the failures are arranged with a
    directory where a file has to be written, which refuses every user, and with
    a failing `mv` on PATH.
    """

    def _run(self, root, script, env=None):
        return subprocess.run(
            ["bash", str(script)],
            capture_output=True,
            text=True,
            env=env or _fixture_env(HARNESS_FIXTURE_SLEEP="0"),
            check=False,
        )

    def _assert_reported(self, result):
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("could not publish this run's results", result.stderr)

    def test_a_clearing_step_that_fails_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _build_fixture(root)
            # `rm -f` refuses a directory for every user, root included.
            (root / ".coverage").mkdir()
            self._assert_reported(self._run(root, script))

    def test_a_move_that_fails_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _build_fixture(root)
            # The shard names carry a pid and a random suffix, so the move
            # cannot be blocked by preparing its destination, and within one
            # filesystem it is a rename that permissions do not stop under root.
            # A failing `mv` earlier on PATH is the portable way in. The sentinel
            # is asserted so that a script which stopped calling `mv` -- or
            # called it by absolute path -- fails here instead of passing.
            shim_dir = root / "shim"
            shim_dir.mkdir()
            sentinel = root / "mv-was-called"
            shim = shim_dir / "mv"
            shim.write_text(f'#!/bin/sh\n: > "{sentinel}"\nexit 1\n')
            shim.chmod(0o755)
            env = _fixture_env(HARNESS_FIXTURE_SLEEP="0")
            env["PATH"] = f"{shim_dir}:{env['PATH']}"

            self._assert_reported(self._run(root, script, env))
            self.assertTrue(sentinel.exists(), "the failing `mv` was never called")

    def test_a_log_write_that_fails_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _build_fixture(root)
            (root / "unittest-output.log").mkdir()
            self._assert_reported(self._run(root, script))

    def test_an_assembly_write_that_fails_publishes_nothing(self):
        # The run's own log is evidence: `make test` reads it to decide whether
        # anything was skipped, so an append that failed half way would publish
        # a log missing those shards and pass the skip gate by omission. The
        # shim fails the per-shard appends and lets the run's own log through,
        # which is how the two `cat` calls are told apart.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _build_fixture(root)

            clean = self._run(root, script)
            self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
            published = root / "unittest-output.log"
            published.write_text("PREVIOUS COMPLETE RUN\n" + published.read_text())

            shim_dir = root / "shim"
            shim_dir.mkdir()
            sentinel = root / "cat-was-refused"
            shim = shim_dir / "cat"
            shim.write_text(
                "#!/bin/sh\n"
                "for arg in \"$@\"; do\n"
                "  case \"$arg\" in\n"
                "    */unittest-output.log) exec /bin/cat \"$@\" ;;\n"
                "  esac\n"
                "done\n"
                f': > "{sentinel}"\n'
                "exit 1\n"
            )
            shim.chmod(0o755)
            env = _fixture_env(HARNESS_FIXTURE_SLEEP="0")
            env["PATH"] = f"{shim_dir}:{env['PATH']}"

            blocked = self._run(root, script, env)
            self.assertEqual(blocked.returncode, 1, blocked.stdout + blocked.stderr)
            self.assertIn("could not assemble this run's log", blocked.stderr)
            self.assertTrue(sentinel.exists(), "the failing `cat` was never called")
            self.assertTrue(
                published.read_text().startswith("PREVIOUS COMPLETE RUN"),
                "a run that could not assemble its log published anyway",
            )


class AssemblyWindowTests(unittest.TestCase):
    """A launcher that dies while the log is being assembled leaves no orphan."""

    def test_a_launcher_dying_during_assembly_publishes_nothing(self):
        # The window between the shard `wait` and the publish is why the
        # watchdog stand-down sits after the assembly loop rather than before
        # it. Nothing asserted that until now: moving the stand-down back up to
        # the shard `wait` left every other test in this module green.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _build_fixture(root, widen_assembly=True)
            env = _fixture_env(HARNESS_FIXTURE_SLEEP="0")

            # Only the second run is the one under test; the first need not hold.
            first = subprocess.run(
                ["bash", str(script)],
                capture_output=True,
                text=True,
                env={**env, "HARNESS_ASSEMBLY_TENTHS": "0"},
                check=False,
            )
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)

            # A marker the orphan would erase by publishing over it.
            published = root / "unittest-output.log"
            marker = "PREVIOUS COMPLETE RUN\n" + published.read_text()
            published.write_text(marker)

            # The first run left one behind; waiting on a stale sentinel would
            # sample the second run before it had started anything.
            sentinel = root / CONCAT_SENTINEL
            sentinel.unlink()

            log = root / "assembly.log"
            parent = subprocess.Popen(
                ["bash", "-c", 'bash "$0" > "$1" 2>&1', str(script), str(log)],
                env=env,
            )
            tree = []
            try:
                self.assertTrue(
                    _wait_for(sentinel.exists, timeout=120),
                    "the run never reached the log-assembly step",
                )
                tree = _descendants(parent.pid)
                self.assertTrue(tree, "the run had already finished")

                parent.kill()
                parent.wait(timeout=30)

                self.assertTrue(
                    _wait_for(
                        lambda: not [pid for pid in tree if _alive(pid)],
                        timeout=60,
                    ),
                    "the run outlived the launcher that died during assembly: "
                    f"{[pid for pid in tree if _alive(pid)]}",
                )
            finally:
                if parent.poll() is None:
                    parent.kill()
                    parent.wait(timeout=30)
                for pid in tree:
                    try:
                        os.kill(pid, 9)
                    except OSError:
                        pass

            self.assertTrue(
                published.read_text().startswith("PREVIOUS COMPLETE RUN"),
                "the orphan published over the last complete run's results",
            )
            self.assertEqual(len(_shards(root)), 2, _shards(root))


class PublishSignalTests(unittest.TestCase):
    """An operator's signal must not cut the publish in half."""

    def test_a_signal_during_the_publish_cannot_halve_the_root(self):
        # Standing the watchdog down does not make the publish uninterruptible:
        # the INT/TERM/HUP trap would still fire between the `rm` and the `mv`
        # and exit with the old shards deleted and the new ones never moved in.
        # Reproduced with the window held open, before the signals were masked:
        # `exit=143 terms=13 blocks=2 shards=0` -- no coverage at the root at
        # all, under a log describing the run before it, which is what a later
        # `coverage combine` reports as "no data collected" over a passing suite.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _build_fixture(root, widen_publish=True)
            env = _fixture_env(HARNESS_FIXTURE_SLEEP="1")

            # Only the second run is the one under test; the first need not hold.
            first = subprocess.run(
                ["bash", str(script)],
                capture_output=True,
                text=True,
                env={**env, "HARNESS_PUBLISH_TENTHS": "0"},
                check=False,
            )
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            # The first run left one behind; waiting on a stale sentinel would
            # signal the second run before it had started anything.
            sentinel = root / PUBLISH_SENTINEL
            sentinel.unlink()

            log = root / "second.log"
            with open(log, "w", encoding="utf-8") as handle:
                second = subprocess.Popen(
                    ["bash", str(script)],
                    stdout=handle,
                    stderr=subprocess.STDOUT,
                    env=env,
                )
                try:
                    # The run says when it is inside the window: its sentinel
                    # follows the destructive `rm`, and the hold keeps the `mv`
                    # back until the release below. The bound is generous on
                    # purpose; a run that ends early stops the wait at once.
                    # It used to wait 60 s for any child process, and lost that
                    # race under gate load (sd:2826).
                    _wait_for(
                        lambda: sentinel.exists() or second.poll() is not None,
                        timeout=900,
                    )
                    self.assertTrue(
                        sentinel.exists(),
                        f"the run never reached the publish: {log.read_text()}",
                    )
                    self.assertEqual(_shards(root), [], "the sentinel came before the `rm`")
                    delivered = 0
                    while second.poll() is None and delivered < 20:
                        try:
                            os.kill(second.pid, signal.SIGTERM)
                        except OSError:
                            break
                        delivered += 1
                        time.sleep(0.05)
                    self.assertGreater(
                        delivered,
                        0,
                        "no signal reached the run; this assertion tested nothing",
                    )
                    (root / PUBLISH_RELEASE).touch()
                    second.wait(timeout=900)
                finally:
                    if second.poll() is None:
                        second.kill()
                    second.wait(timeout=30)

            self.assertEqual(second.returncode, 0, log.read_text())
            self.assertEqual(_blocks(root), 2, (root / "unittest-output.log").read_text())
            self.assertEqual(len(_shards(root)), 2, _shards(root))



HOLD_SLOT = """
import fcntl, sys, time
handle = open(sys.argv[1], "a")
fcntl.flock(handle, fcntl.LOCK_EX)
print("held", flush=True)
time.sleep(600)
"""


def _hold_slot(lock):
    """A process that holds `lock` the way a run does, until it is killed."""
    lock.parent.mkdir(parents=True, exist_ok=True)
    holder = subprocess.Popen([sys.executable, "-c", HOLD_SLOT, str(lock)], stdout=subprocess.PIPE, text=True)
    assert holder.stdout.readline() == "held\n"
    holder.stdout.close()
    return holder


def _slot_free(lock):
    """True when nothing holds `lock`: this process can take it and let it go."""
    import fcntl

    with open(lock, "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(handle, fcntl.LOCK_UN)
    return True


class GateSlotTests(unittest.TestCase):
    """sd:1541. At most `SD_GATE_SLOTS` local runs at once on one machine.

    On 2026-09-25 the load average reached 157 while several gates ran
    together, and a 30 s test bound failed three of them. `make test` sets
    the cap; a direct run, CI and every nested run have none. A slot is a
    kernel lock, so a slot is free exactly when no live process holds it.
    """

    def slot_env(self, root, **overrides):
        settings = dict(SD_GATE_SLOTS="1", SD_GATE_SLOTS_DIR=str(root / "slots"),
                        SD_GATE_SLOT_POLL="0.2", SD_GATE_LOAD_MAX="0", SD_GATE_SETTLE_SECONDS="0",
                        CI="", GITHUB_ACTIONS="")
        return _fixture_env(**dict(settings, **overrides))

    def test_a_second_run_waits_for_the_one_slot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _build_fixture(root)
            lock = root / "slots" / "slot.1.lock"
            slow = subprocess.Popen(["bash", str(script)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    env=self.slot_env(root, HARNESS_FIXTURE_SLEEP="4"))
            try:
                self.assertTrue(_wait_for(lambda: lock.exists() and not _slot_free(lock), timeout=60))
                fast = subprocess.run(["bash", str(script)], capture_output=True, text=True, check=False,
                                      env=self.slot_env(root, HARNESS_FIXTURE_SLEEP="0"), timeout=300)
                self.assertEqual(fast.returncode, 0, fast.stdout + fast.stderr)
                self.assertIn("waiting for a gate slot", fast.stderr)
                self.assertIsNotNone(slow.poll(), "the second run finished while the first held the slot")
            finally:
                if slow.poll() is None:
                    slow.kill()
                slow.wait()
            self.assertTrue(_slot_free(lock))

    def test_a_killed_holders_slot_is_taken_without_a_wait(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _build_fixture(root)
            lock = root / "slots" / "slot.1.lock"
            holder = _hold_slot(lock)
            holder.kill()
            holder.wait()
            fast = subprocess.run(["bash", str(script)], capture_output=True, text=True, check=False,
                                  env=self.slot_env(root, HARNESS_FIXTURE_SLEEP="0"), timeout=300)
            self.assertEqual(fast.returncode, 0, fast.stdout + fast.stderr)
            self.assertNotIn("waiting for a gate slot", fast.stderr)
            self.assertTrue(_slot_free(lock))

    def test_a_waiter_removes_nothing_from_the_slot_directory(self):
        """#1195 review. No waiter judges a holder dead, so none deletes a slot.

        Both earlier designs removed a slot they judged stale, and two waiters
        could remove each other's new slots that way. The holder here has an
        old lock file with a dead pid in it; only the lock counts.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _build_fixture(root)
            lock = root / "slots" / "slot.1.lock"
            holder = _hold_slot(lock)
            gone = subprocess.Popen(["true"])
            gone.wait()
            lock.write_text(f"{gone.pid}\n")
            old = time.time() - 3600
            os.utime(lock, (old, old))
            try:
                err = root / "stderr.log"
                with err.open("w") as err_file:
                    waiter = subprocess.Popen(["bash", str(script)], stdout=subprocess.DEVNULL, stderr=err_file,
                                              env=self.slot_env(root, HARNESS_FIXTURE_SLEEP="0"))
                try:
                    self.assertTrue(_wait_for(lambda: "waiting for a gate slot" in err.read_text(), timeout=60),
                                    err.read_text())
                    time.sleep(1)
                    self.assertIsNone(waiter.poll(), "the waiter ran while a live process held the slot")
                    # sd:2262 adds the queue's own files; no slot file is removed.
                    self.assertEqual(sorted((root / "slots").glob("slot.*")), [lock])
                    self.assertEqual(lock.read_text(), f"{gone.pid}\n")
                    holder.kill()
                    holder.wait()
                    waiter.wait(timeout=300)
                finally:
                    if waiter.poll() is None:
                        waiter.kill()
                    waiter.wait()
                self.assertEqual(waiter.returncode, 0, err.read_text())
            finally:
                if holder.poll() is None:
                    holder.kill()
                holder.wait()
            self.assertTrue(_slot_free(lock))

    def debug_hook(self, root, pattern, action):
        """A `BASH_ENV` file that runs `action` once, before the first command matching `pattern`.

        It drives the real script to one instant, deterministically, and
        leaves a flag behind so a test can tell the hook fired.
        """
        fired = root / "hook-fired"
        hook = root / "hook.env"
        hook.write_text(
            "set -o functrace\n"
            f"trap 'case \"$BASH_COMMAND\" in {pattern}) "
            f"if mkdir -- \"{fired}\" 2>/dev/null; then {action}; fi;; esac' DEBUG\n"
        )
        return hook, fired

    def test_a_signal_before_the_pid_is_written_releases_the_slot(self):
        """sd:1558. The slot is the run's from the lock on, so its exit frees it."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _build_fixture(root)
            hook, fired = self.debug_hook(root, 'printf*gate_slot*', "kill -TERM $$")
            run = subprocess.run(["bash", str(script)], capture_output=True, text=True, check=False,
                                 env=self.slot_env(root, HARNESS_FIXTURE_SLEEP="0", BASH_ENV=str(hook)),
                                 timeout=300)
            self.assertTrue(fired.is_dir(), "the hook never fired; this test asserted nothing")
            self.assertEqual(run.returncode, 143, run.stdout + run.stderr)
            self.assertTrue(_slot_free(root / "slots" / "slot.1.lock"))

    def orphan_waiter(self, root, script, **env):
        """A run started in the background by a launcher shell: (launcher, log, child-pid file)."""
        log = root / "run.log"
        child = root / "child.pid"
        launcher = subprocess.Popen(
            ["bash", "-c", 'bash "$0" > "$1" 2>&1 & printf "%s\\n" "$!" > "$2"; wait "$!"',
             str(script), str(log), str(child)],
            env=self.slot_env(root, HARNESS_FIXTURE_SLEEP="0", **env))
        self.assertTrue(_wait_for(lambda: log.exists() and "waiting for a gate slot" in log.read_text(),
                                  timeout=60), log.read_text() if log.exists() else "no log")
        return launcher, log, int(child.read_text())

    def assert_orphan_stops_unstarted(self, log, waiter):
        stopped = _wait_for(lambda: not _alive(waiter), timeout=30)
        self.assertTrue(stopped, f"the orphaned waiter {waiter} still polls: {log.read_text()}")
        self.assertIn("the process that started this test run exited", log.read_text())
        self.assertNotIn("run-tests: start ", log.read_text(), "the orphan went on to start the run")

    def test_a_waiter_whose_launcher_exits_stops_without_a_slot(self):
        """#1195 review. The watchdog starts with the shards, after the wait.

        A waiter whose launcher died would otherwise poll on as an orphan,
        take the slot when it came free, and start shards unwatched.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _build_fixture(root)
            lock = root / "slots" / "slot.1.lock"
            holder = _hold_slot(lock)
            waiter = None
            launcher = None
            try:
                launcher, log, waiter = self.orphan_waiter(root, script)
                launcher.kill()
                launcher.wait(timeout=30)
                self.assert_orphan_stops_unstarted(log, waiter)
                self.assertFalse(_slot_free(lock), "the holder lost its slot")
            finally:
                if launcher is not None and launcher.poll() is None:
                    launcher.kill()
                    launcher.wait()
                if waiter is not None and _alive(waiter):
                    os.kill(waiter, signal.SIGKILL)
                holder.kill()
                holder.wait()

    def test_a_slot_freed_while_the_orphan_sleeps_is_not_used(self):
        """#1195 review. The launcher exits and the slot frees in one poll sleep.

        The waiter wakes to a free slot. It must check the launcher before it
        takes one, and stop, not start the run.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _build_fixture(root)
            lock = root / "slots" / "slot.1.lock"
            holder = _hold_slot(lock)
            waiter = None
            launcher = None
            try:
                launcher, log, waiter = self.orphan_waiter(root, script, SD_GATE_SLOT_POLL="3")
                launcher.kill()
                launcher.wait(timeout=30)
                holder.kill()
                holder.wait()
                self.assert_orphan_stops_unstarted(log, waiter)
                self.assertTrue(_slot_free(lock))
            finally:
                if launcher is not None and launcher.poll() is None:
                    launcher.kill()
                    launcher.wait()
                if waiter is not None and _alive(waiter):
                    os.kill(waiter, signal.SIGKILL)
                if holder.poll() is None:
                    holder.kill()
                holder.wait()

    def test_the_slot_wait_runs_under_the_system_bash(self):
        """sd:1996 review. macOS `/bin/bash` is 3.2: no `{fd}` allocation, no safe empty arrays.

        `make test` runs `bash` from `PATH`, which can be that one, and it takes
        a slot before any test starts.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _build_fixture(root)
            run = subprocess.run(["/bin/bash", str(script)], capture_output=True, text=True, check=False,
                                 env=self.slot_env(root, SD_GATE_SLOTS="2", HARNESS_FIXTURE_SLEEP="0"), timeout=300)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertIn("run-tests: start ", run.stderr)
            # sd:2262 adds the queue's files and a holder's `slot.N.info` beside the locks.
            self.assertEqual(sorted(path.name for path in (root / "slots").glob("slot.*.lock")),
                             ["slot.1.lock", "slot.2.lock"])
            self.assertTrue(all(_slot_free(root / "slots" / f"slot.{index}.lock") for index in (1, 2)))

    def test_without_a_cap_no_slot_is_taken(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _build_fixture(root)
            env = self.slot_env(root, HARNESS_FIXTURE_SLEEP="0")
            del env["SD_GATE_SLOTS"]
            fast = subprocess.run(["bash", str(script)], capture_output=True, text=True, check=False,
                                  env=env, timeout=300)
            self.assertEqual(fast.returncode, 0, fast.stdout + fast.stderr)
            self.assertFalse((root / "slots").exists())

    def test_make_test_sets_the_cap_and_a_holder_lifts_it_for_its_children(self):
        makefile = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")
        self.assertIn('SD_GATE_SLOTS ?= $(shell "$(PYTHON)" lib/sd_pack/sd_gate_slots.py count', makefile)
        self.assertIn('SD_GATE_SLOTS="$(SD_GATE_SLOTS)"', makefile)
        self.assertIn("export SD_GATE_SLOTS=0", HARNESS.read_text(encoding="utf-8"))


class RunHeaderTests(unittest.TestCase):
    """sd:1407. A run names the tree it ran against, at its start and its end.

    On 2026-09-23 a run reported failures against edits made after it had
    imported the old modules, and a second run wrote into the same log with
    nothing marking either. The header and the footer carry one pid.
    """

    def test_a_run_prints_its_head_dirty_count_and_pid_at_both_ends(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _build_fixture(root)
            for args in (["init", "-q"], ["add", "-A"],
                         ["-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "fixture"]):
                subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
            head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], check=True,
                                  capture_output=True, text=True).stdout.strip()
            (root / "untracked.txt").write_text("x\n")
            run = subprocess.run(["bash", str(script)], capture_output=True, text=True, check=False,
                                 env=_fixture_env(HARNESS_FIXTURE_SLEEP="0"), timeout=300)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            # stderr, because stdout is the run log and must equal unittest-output.log.
            self.assertNotIn("run-tests: start ", run.stdout)
            self.assertNotIn("run-tests: end ", run.stdout)
            lines = run.stderr.splitlines()
            start = [line for line in lines if line.startswith("run-tests: start ")]
            end = [line for line in lines if line.startswith("run-tests: end ")]
            self.assertEqual(len(start), 1, run.stderr)
            self.assertEqual(len(end), 1, run.stderr)
            self.assertLess(lines.index(start[0]), lines.index(end[0]))
            self.assertIn(f"head={head}", start[0])
            self.assertIn("dirty=1", start[0])
            pid = start[0].split("pid=")[1].split()[0]
            self.assertIn(f"pid={pid}", end[0])
            self.assertIn(f"head={head}", end[0])
            self.assertIn("exit=0", end[0])

    def test_outside_a_repository_the_head_is_named_as_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _build_fixture(root)
            run = subprocess.run(["bash", str(script)], capture_output=True, text=True, check=False,
                                 env=_fixture_env(HARNESS_FIXTURE_SLEEP="0", GIT_CEILING_DIRECTORIES=str(root.parent)),
                                 timeout=300)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertIn("head=unknown dirty=unknown", run.stderr)


def _running_module(pid, module):
    """True once a process under `pid` runs `module`'s tests."""
    for child in _descendants(pid):
        command = subprocess.run(["ps", "-o", "command=", "-p", str(child)],
                                 capture_output=True, text=True, check=False).stdout
        if module in command:
            return True
    return False


class InterruptedRunTests(unittest.TestCase):
    """sd:3414. A run cut off at a gate's timeout names the shard that never finished.

    Shard output waits in per-shard logs until every shard is done, and an
    interrupted run deletes them, so three timed-out gates said nothing about which shard hung.
    """

    def test_a_terminated_run_names_the_shard_that_had_not_finished(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _build_fixture(root)
            log = root / "run.log"
            with open(log, "w", encoding="utf-8") as handle:
                # Its own group, as `sd_lib.run_group` starts a check, which ends the whole group at the deadline.
                run = subprocess.Popen(["bash", str(script)], stdout=handle, stderr=subprocess.STDOUT,
                                       env=_fixture_env(HARNESS_FIXTURE_SLEEP="120"), start_new_session=True)
                try:
                    self.assertTrue(_wait_for(lambda: _running_module(run.pid, "test_aaa_slow"), timeout=120),
                                    log.read_text())
                    os.killpg(run.pid, signal.SIGTERM)
                    run.wait(timeout=60)
                finally:
                    if run.poll() is None:
                        os.killpg(run.pid, signal.SIGKILL)
                    run.wait(timeout=30)
            output = log.read_text()
            self.assertEqual(run.returncode, 143, output)
            self.assertRegex(output, r"(?m)^shard tests\.test_aaa_slow\S*: start$")

    def test_a_terminated_run_dumps_the_hung_tests_traceback(self):
        """sd:10991. A hung shard's log tail and a faulthandler dump of it reach the run's output.

        The header alone named `tests.test_sd_status` but no test, so the hang
        could not be traced to the call that blocked.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _build_fixture(root)
            log = root / "run.log"
            started = root / "slow-started"
            with open(log, "w", encoding="utf-8") as handle:
                run = subprocess.Popen(["bash", str(script)], stdout=handle, stderr=subprocess.STDOUT,
                                       env=_fixture_env(HARNESS_FIXTURE_SLEEP="120",
                                                        HARNESS_FIXTURE_STARTED=str(started)),
                                       start_new_session=True)
                try:
                    self.assertTrue(_wait_for(started.exists, timeout=120), log.read_text())
                    os.killpg(run.pid, signal.SIGTERM)
                    run.wait(timeout=60)
                finally:
                    if run.poll() is None:
                        os.killpg(run.pid, signal.SIGKILL)
                    run.wait(timeout=30)
            output = log.read_text()
            self.assertEqual(run.returncode, 143, output)
            self.assertIn("most recent call first", output)
            self.assertRegex(output, r'File "[^"]*test_aaa_slow\.py", line \d+ in test_slow')



GH_CALLER = """import subprocess
import unittest


class Calls(unittest.TestCase):
    def test_bare_gh(self):
        subprocess.run(["gh", "pr", "list"], capture_output=True, check=False)
"""

GH_STUBBED = """import os
import pathlib
import subprocess
import tempfile
import unittest


class Stubbed(unittest.TestCase):
    def test_own_stub(self):
        with tempfile.TemporaryDirectory() as stubs:
            stub = pathlib.Path(stubs, "gh")
            stub.write_text("#!/bin/sh\\necho stubbed\\n")
            stub.chmod(0o755)
            env = {**os.environ, "PATH": stubs + os.pathsep + os.environ["PATH"]}
            run = subprocess.run(["gh", "pr", "list"], capture_output=True, text=True, env=env, check=False)
        self.assertEqual((run.returncode, run.stdout), (0, "stubbed\\n"))
"""


class GhGuardTests(unittest.TestCase):
    """sd:12842: a test that reaches the real `gh` fails the run, by name.

    Three lane rounds went to tests that reached live GitHub (sd:12634). The
    guard sits behind a test's own stub, so a stubbed test still passes.
    """

    def _run(self, module):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        script = _build_fixture(root)
        (root / "tests" / "test_cc_gh.py").write_text(module)
        return subprocess.run(["bash", str(script)], capture_output=True, text=True, check=False,
                              env=_fixture_env(HARNESS_FIXTURE_SLEEP="0"), timeout=300)

    def test_a_bare_gh_call_fails_the_run_naming_the_test(self):
        run = self._run(GH_CALLER)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("real gh calls:", run.stdout)
        self.assertIn("gh pr list (from tests.test_cc_gh.Calls.test_bare_gh)", run.stdout)

    def test_a_test_with_its_own_stub_passes(self):
        run = self._run(GH_STUBBED)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertNotIn("real gh calls:", run.stdout)


if __name__ == "__main__":
    unittest.main()
