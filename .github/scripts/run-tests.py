#!/usr/bin/env python3
"""Parallel test runner: one unittest shard per module, `SPLIT_MODULES` split by test id.

Coverage's `--parallel-mode` writes one data file per shard, which a later
`coverage combine` merges. The run writes unittest-output.log for the
skipped-test gate and exits non-zero when a shard's tests fail.

Both land at the repo root, where `make test` reads them, only once the run
is over: a run in progress writes to a private directory and publishes at the
end. An interrupted run publishes nothing, so the root keeps the last
complete run's results, not a mixture of two (item 522).

Its output lines are contracts: `sd_ship_review`, `sd_gate_fix`,
`sd_lane_queue`, `sd_lane_base` and `sd-check` match them. The table in
docs/work/2026-12-21-run-tests-python/design.md names each one's reader.

Env:
  PYTHON_BIN     interpreter to run (default: python3)
  TEST_WORKERS   workers (default: all CPUs in CI; locally `sd.gate_workers`,
                 else five eighths of the CPUs over the machine's gate cap,
                 rounded up; no cap reads as a cap of two). A run under the
                 only gate that holds a slot or waits for one runs the free
                 slots' share too, up to five eighths of the CPUs
  TEST_SUITE     modules to run alone (`make test SUITE=`)
  TEST_CHANGED_FILES  paths for the changed-files fast path (`CHANGED=`)
  SD_GATE_SLOTS  local runs at once on this machine; unset or 0 is no cap

Stdlib only: a fixture copies this file alone and runs it.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import os
import pathlib
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence

ROOT = pathlib.Path(__file__).resolve().parents[2]
SELECTOR = ROOT / ".github/scripts/select-tests.py"
SLOTS_HELPER = ROOT / "lib/sd_pack/sd_gate_slots.py"

#: Every test module: the pack's, the library's (sd:3323) and the dashboard's (sd:5987).
SUITES = ("tests/test_*.py", "tests/sd_db/test_*.py", "dashboard/tests/test_*.py")

#: Constant guards every shard gets; `sd_ship_review.runner_guards` reads this literal for a flake's rerun.
#: No test reaches the real Jev (sd:2136): `JEV_ENABLED=0` makes it answer "cannot answer here", and
#: `JEV_SD_DOCS_LINT=0` skips a probe that records its decline (sd:2762). Git's automatic maintenance is off:
#: a detached repack races the cleanup of a short-lived fixture repository.
RUNNER_GUARD = {
    "JEV_ENABLED": "0",
    "JEV_SD_DOCS_LINT": "0",
    "JEV_METER": "0",
    "JEV_CORPUS": "0",
    "JEV_TRACES_URL": "0",
    "GIT_CONFIG_COUNT": "3",
    "GIT_CONFIG_KEY_0": "maintenance.auto",
    "GIT_CONFIG_VALUE_0": "false",
    "GIT_CONFIG_KEY_1": "gc.auto",
    "GIT_CONFIG_VALUE_1": "0",
    "GIT_CONFIG_KEY_2": "receive.autogc",
    "GIT_CONFIG_VALUE_2": "false",
}

#: The paths a shard of these tests gets on PYTHONPATH instead of the coverage hook (sd:3323, sd:5987): these
#: suites run nothing `.coveragerc` includes, and the hook's warning reached a stderr their tests compare.
#: `sd_ship_review.SHARD_PATHS` is the same table.
SHARD_PATHS: dict[str, tuple[str, ...]] = {
    "dashboard.tests.": ("dashboard", "lib", "dashboard/tests"),
    "tests.sd_db.": (),
}

#: Modules split by test id into up to `workers` parts, each a long tail when run whole (#907, sd:9925). A
#: number above 0 caps a part at that many ids, so the module takes more parts than workers (sd:13238):
#: tests.test_sd_ship runs about 8 s a test under gate load. A split runs a class or module fixture once per
#: part, so a module that has one stops the run (`LIST_IDS`). A name no file matches is skipped.
SPLIT_MODULES = {
    "tests.test_sd_ship": 24,
    "tests.test_sd_ship_dispositions": 0,
    "tests.test_sd_ship_disposition_guards": 0,
    "tests.test_sd_lane": 0,
    "tests.sd_db.test_build_run": 0,
}

#: How many rows each `slowest` block holds.
SLOWEST = 10
#: How often, at most, a run asks how many gates hold a slot or wait for one (seconds).
GATES_EVERY = 5.0
#: Prints that count from the slot helper's read-only snapshot, the one `sd today` reads: under the queue
#: lock, creating nothing. Its one argument is the helper's folder. A snapshot that failed prints nothing.
GATES = ("import os, sys; sys.path.insert(0, sys.argv[1]); import sd_gate_slots; "
         "report = sd_gate_slots.machine_snapshot(os.environ); "
         "print(len(report['holders']) + len(report['waiters']))")
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
LAUNCHER_EXITED = "error: the process that started this test run exited; terminating the run and its shards."

#: Prints a module's test ids, loaded as `python -m unittest <module>` loads them. Exits 1 when it does not
#: import or holds no test, 3 with their names when it holds a fixture that must run once.
LIST_IDS = '''
import sys
import unittest


def walk(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from walk(test)
        else:
            yield test


tests = list(walk(unittest.defaultTestLoader.loadTestsFromName(sys.argv[1])))
if not tests or any(type(test).__module__.startswith("unittest.") for test in tests):
    sys.exit(1)
fixtures = set()
for cls in {type(test) for test in tests}:
    for name in ("setUpClass", "tearDownClass"):
        defined = next(klass for klass in cls.__mro__ if name in vars(klass))
        if defined.__module__.split(".")[0] != "unittest":
            fixtures.add(f"{defined.__module__}.{defined.__qualname__}.{name}")
for module_name in {type(test).__module__ for test in tests} | {sys.argv[1]}:
    module = sys.modules.get(module_name)
    for name in ("setUpModule", "tearDownModule", "load_tests"):
        if hasattr(module, name):
            fixtures.add(f"{module_name}.{name}")
if fixtures:
    print("\\n".join(sorted(fixtures)), file=sys.stderr)
    sys.exit(3)
print("\\n".join(test.id() for test in tests))
'''

#: What each shard runs: `python -m unittest`, plus a faulthandler dump on SIGUSR1 for an interrupted run
#: (sd:10991), the running test's id for the gh guard (sd:12842), and each test's seconds beside the pid file.
#: Written into the work directory, so a fixture that copies the runner alone still runs. `sys.path[0]` is the
#: working directory, as `-m` sets it. The pid is written after the handler stands: SIGUSR1 ends a process with none.
SHARD_MAIN = '''import faulthandler
import os
import signal
import sys
import unittest

sys.path[0] = os.getcwd()
faulthandler.register(signal.SIGUSR1, all_threads=True)
_pid_file = os.environ.pop("SD_SHARD_PID_FILE")
with open(_pid_file, "w") as pid:
    print(os.getpid(), file=pid)
_start, _duration = unittest.TestResult.startTest, unittest.TestResult.addDuration


def _named(result, test):
    os.environ["SD_TEST_ID"] = test.id()
    return _start(result, test)


def _timed(result, test, elapsed):
    # `type(test).id`: a fixture may store its own value on `self.id`.
    try:
        with open(_pid_file + ".seconds", "a", encoding="utf-8", errors="replace") as seconds:
            seconds.write(f"{elapsed:.3f} {type(test).id(test)}\\n")
    except OSError:
        pass  # a timing is a hint; losing one fails no test
    return _duration(result, test, elapsed)


unittest.TestResult.startTest, unittest.TestResult.addDuration = _named, _timed
sys.argv[0] = "python -m unittest"
unittest.main(module=None)
'''


class Refused(Exception):
    """The run cannot go on; the message is its last word, and it exits 1."""


def emit(descriptor: int, data: bytes) -> None:
    """Write `data` whole and unbuffered, so a signal handler can write in the middle of anything."""
    view = memoryview(data)
    while view:
        view = view[os.write(descriptor, view):]


def say(text: str) -> None:
    """One message on stderr: stdout is the run log, byte for byte."""
    with contextlib.suppress(OSError):
        emit(2, f"{text}\n".encode(errors="replace"))


def in_ci() -> bool:
    return bool(os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"))


def number(text: str, default: int) -> int:
    """`text` as a non-negative count, else `default`: plain ASCII digits, few enough for `int`."""
    return int(text) if re.fullmatch(r"[0-9]{1,9}", text) else default


def output(argv: Sequence[str], *, quiet: bool = False, env: Mapping[str, str] | None = None,
           given: bytes = b"", timeout: float | None = None) -> bytes | None:
    """The command's stdout, or None when it fails, cannot start or runs past `timeout` seconds."""
    try:
        done = subprocess.run(argv, input=given, stdout=subprocess.PIPE, env=env, check=False,
                              stderr=subprocess.DEVNULL if quiet else None, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout if done.returncode == 0 else None


def answer(argv: Sequence[str], *, quiet: bool = False, timeout: float | None = None) -> str:
    """`output` as stripped text, "" for a failure."""
    return (output(argv, quiet=quiet, timeout=timeout) or b"").decode(errors="replace").strip()


def git(*args: str, env: Mapping[str, str] | None = None, given: bytes = b"") -> bytes | None:
    return output(["git", "-C", str(ROOT), *args], quiet=True, env=env, given=given)


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def test_python() -> str:
    """`PYTHON_BIN` as an absolute path."""
    name = os.environ.get("PYTHON_BIN") or "python3"
    found = shutil.which(name)
    if found is None:
        raise Refused(f"error: PYTHON_BIN must resolve to an executable (got '{name}')")
    return os.path.abspath(found)


def lone_workers(share: int, pool: int, cores: int) -> int:
    """How many shards a gate runs while no other gate holds a slot or waits for one (pack sd:15860).

    The free slots' share with its own: `share` times the `pool`, up to five eighths of the CPUs, the load
    the whole pool is sized for (sd:11819), and never under `share`. A lone pack gate ran 5 shards on 16
    CPUs for 26 minutes. A share set low by hand stays low: two slots of 2 make 4.
    """
    return max(share, min(share * pool, (cores * 5 + 7) // 8))


def shard_limit(share: int, lone: int, gates: int | None) -> int:
    """How many shards may run now: `lone` while this run's gate is the only one, else `share`.

    `gates` counts the gates that hold a slot or wait for one, this run's included; None is a count the
    helper did not give, which keeps the share.
    """
    return lone if gates is not None and gates <= 1 else share


def worker_count(python: str) -> tuple[int, int]:
    """How many shards run at once, and how many while this run's gate is the only one (`lone_workers`).

    The first is `TEST_WORKERS`, every CPU in CI, else this gate's share of the CPUs; the second is the
    first wherever one of those set it, or no helper can count the gates.
    The share follows the cap the gate took its slot under, so the pool's full load is bounded whatever the cap
    (sd:2607): `SD_GATE_POOL_SIZE` from a holder such as `sd-check`, else this run's own `SD_GATE_SLOTS`. It is
    five eighths, since a shard starts git and Python children and loads more than one CPU (sd:11819).
    `sd.gate_workers` sets it by hand (sd:9925).
    """
    given = os.environ.get("TEST_WORKERS")
    if given:
        if not number(given, 0):
            raise Refused(f"error: TEST_WORKERS must be a positive integer (got '{given}')")
        return number(given, 0), number(given, 0)
    cores = max(1, number(answer(["getconf", "_NPROCESSORS_ONLN"], quiet=True), 4))
    if in_ci():
        return cores, cores
    pool = number(os.environ.get("SD_GATE_POOL_SIZE") or os.environ.get("SD_GATE_SLOTS") or "", 0) or 2
    share = (cores * 5 + 8 * pool - 1) // (8 * pool)
    if not SLOTS_HELPER.is_file():
        return max(1, share), max(1, share)
    share = max(1, number(answer([python, str(SLOTS_HELPER), "workers"]), share))
    return share, lone_workers(share, pool, cores)


def test_modules() -> list[str]:
    """Every test module, dotted, the largest file first: size approximates runtime, which shortens the tail."""
    paths = [path for pattern in SUITES for path in ROOT.glob(pattern)]
    names = [(-path.lstat().st_size, path.relative_to(ROOT).as_posix()) for path in paths]
    return [name.removesuffix(".py").replace("/", ".") for _, name in sorted(names)]


def launcher_exited(runner: int, launcher: int) -> bool:
    """True only on a reparent `ps` can read: an unreadable `ps` is not an exit."""
    parent = answer(["ps", "-o", "ppid=", "-p", str(runner)], quiet=True)
    return bool(parent) and parent != str(launcher)


def watch(runner: int, launcher: int) -> None:
    """The watchdog process, leader of the shards' group: end the shards once the runner or its launcher is gone.

    A killed parent stops neither the run nor its shards, which then write beside the checkout's next run
    (item 522). It is a process of its own, since a runner that SIGKILL ended reaps nothing. A run whose launcher
    was gone at the start (ppid 1) has none to watch.
    """
    while True:
        time.sleep(2)
        orphaned = os.getppid() != runner
        if not orphaned and (launcher == 1 or not launcher_exited(runner, launcher)):
            continue
        if not orphaned:
            say(LAUNCHER_EXITED)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(os.getpgrp(), signal.SIGTERM)
        if not orphaned:
            with contextlib.suppress(ProcessLookupError):
                os.kill(runner, signal.SIGTERM)
        return


class Runner:
    """One run: its private directory, its gate slot, its shards and what it publishes."""

    def __init__(self) -> None:
        self.launcher = os.getppid()
        self.work = pathlib.Path(tempfile.mkdtemp())
        self.python = ""
        self.env: dict[str, str] = {}
        self.workers = 1
        #: The shards at once while no other gate holds a slot or waits for one; `workers` where that never applies.
        self.lone = 1
        #: Held around the count of running shards, the gates last counted and when to count them next.
        self.room = threading.Condition()
        self.running = 0
        self.gates: int | None = None
        self.ask_at = 0.0
        self.widened = False
        #: The watchdog's pid, which is the shards' process group; 0 while no shard can run.
        self.group = 0
        self.slot: int | None = None
        self.waiter: subprocess.Popen[bytes] | None = None
        self.head = ""
        #: Held around each shard's start, so a stop never misses one that is starting. Re-entrant: the signal
        #: handler takes it on the main thread, which may hold it.
        self.starting = threading.RLock()
        self.stopping = False
        self.unfinished: list[str] = []
        self.finished: list[tuple[int, str, int]] = []

    # -- the shards' environment ---------------------------------------------------------------------------

    def shard_environment(self) -> dict[str, str]:
        """What every shard inherits. Absolute paths, so a child in a temporary directory still finds them.

        `SD_COVERAGE_PROCESS_START`, not coverage's own variable: that one measures every Python child, and
        tests/coverage_sitecustomize starts coverage only in a child `.coveragerc` includes.
        """
        env = {**os.environ, **RUNNER_GUARD}
        env["SD_AI_COMMAND_PACK_PYTHON"] = env.get("SD_AI_COMMAND_PACK_PYTHON") or self.python
        env["SD_COVERAGE_PROCESS_START"] = str(ROOT / ".coveragerc")
        env["COVERAGE_FILE"] = str(self.work / ".coverage")
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(ROOT / "tests/coverage_sitecustomize"),
                                                          os.environ.get("PYTHONPATH"))))
        # The runs a test starts must not wait on the slot this run holds, and a shard whose run took none
        # must not queue for one of its own (review of build/sd-3839).
        env["SD_GATE_SLOTS"] = "0"
        env["PATH"] = os.pathsep.join((str(self.gh_guard()), os.environ.get("PATH", os.defpath)))
        direct = self.direct_git(env["PATH"])
        if direct is not None:
            env["PATH"] = os.pathsep.join((str(direct), env["PATH"]))
        return env

    def gh_guard(self) -> pathlib.Path:
        """A folder whose `gh` records its call and fails (sd:12842): it stands behind every test's own stub and
        before the machine's `gh`, so no test reaches GitHub with the operator's token (sd:12634). The record's
        path is written into it, so a test that rebuilt its environment still records."""
        folder = self.work / "guard"
        folder.mkdir()
        guard = folder / "gh"
        guard.write_text(
            f"#!/bin/sh\ncalls={shlex.quote(str(self.work / 'gh-calls'))}\n"
            'printf "%s\\n" "gh $* (from ${SD_TEST_ID:-a test this run cannot name})" >> "$calls"\n'
            'echo "run-tests: a test called the real gh: gh $*" >&2\nexit 1\n', encoding="utf-8")
        guard.chmod(0o755)
        return folder

    def direct_git(self, path: str) -> pathlib.Path | None:
        """A folder whose `git` is the one macOS's `/usr/bin/git` trampoline starts through xcrun (sd:3179): it
        halved the wall time of a git-heavy module. None unless PATH's git is that trampoline and xcrun answers.
        git finds its templates above its own `bin`, so every other entry of that folder is linked too."""
        found = shutil.which("git", path=path)
        if found is None or os.path.realpath(found) != "/usr/bin/git" or shutil.which("xcrun", path=path) is None:
            return None
        direct = pathlib.Path(answer(["xcrun", "--find", "git"], quiet=True))
        if direct.parts[-2:] != ("bin", "git") or not os.access(direct, os.X_OK):
            return None
        prefix = self.work / "git"
        try:
            (prefix / "bin").mkdir(parents=True)
            (prefix / "bin/git").symlink_to(direct)
            for entry in direct.parent.parent.iterdir():
                if entry.name != "bin":
                    (prefix / entry.name).symlink_to(entry)
        except OSError:
            return None
        return prefix / "bin"

    # -- what runs -----------------------------------------------------------------------------------------

    def select(self, modules: list[str]) -> tuple[list[str], str]:
        """The modules this run takes, and the log's first line when they are not all of them."""
        # Dropped from the shards: a selected module that starts its own runner must not inherit it (sd:14781).
        suite = self.env.pop("TEST_SUITE", "").split()
        if suite:
            wanted = [word.removesuffix(".py").replace("/", ".") for word in suite]
            for want in wanted:
                if want not in modules:
                    raise Refused(f"error: no test module named '{want}'")
            chosen = list(dict.fromkeys(wanted))
            return chosen, f"test selection: suite {' '.join(chosen)}\n"
        changed = os.environ.get("TEST_CHANGED_FILES")
        if changed is None:
            return modules, ""
        if in_ci():
            say("warning: TEST_CHANGED_FILES is ignored under CI; running the full suite")
            return modules, ""
        # Whole lines, never a substring: a longer name must not pull in a shorter one. Any doubt, such as a
        # selector that fails, says `full` (which is no module) or names no module here, runs everything.
        named = output([self.python, str(SELECTOR), "--", *changed.split()], env=self.unmeasured()) or b""
        lines = set(named.decode(errors="replace").split("\n"))
        chosen = [name for name in modules if name in lines]
        if not chosen:
            say("changed-files fast path: running the full suite")
            return modules, ""
        count = f"{len(chosen)} of {len(modules)} modules"
        say(f"changed-files fast path: {count}; not the full suite")
        return chosen, f"test selection: changed files, {count}\n"  # `make test` skips the coverage gates on it

    def unmeasured(self) -> dict[str, str]:
        """The shards' environment without the coverage hook's switch, for this run's own Python children."""
        return {name: value for name, value in self.env.items() if name != "SD_COVERAGE_PROCESS_START"}

    def test_ids(self, module: str) -> list[str]:
        """The ids `module` holds, [] when it cannot be listed; refuses one with a fixture that must run once."""
        done = subprocess.run([self.python, "-c", LIST_IDS, module], env=self.unmeasured(), capture_output=True,
                              stdin=subprocess.DEVNULL, check=False)
        error = done.stderr.decode(errors="replace").strip()
        if done.returncode == 3:
            named = "\n".join(f"  {line}" for line in error.splitlines())
            raise Refused(f"error: {module} is in SPLIT_MODULES, but a split by test id would run these once per "
                          f"shard:\n{named}\nTake {module} out of SPLIT_MODULES in .github/scripts/run-tests.py, "
                          "or move the fixture into setUp.")
        ids = done.stdout.decode(errors="replace").splitlines() if done.returncode == 0 else []
        if not ids:
            say(f"{error}\nwarning: could not list the tests in {module}; running it as one shard".lstrip())
        return ids

    def plan(self, modules: list[str]) -> list[tuple[str, list[str]]]:
        """Each shard's name and the unittest names it runs; the split ones first, since they are the long ones."""
        split: list[tuple[str, list[str]]] = []
        whole: list[tuple[str, list[str]]] = []
        for module in modules:
            ids = self.test_ids(module) if module in SPLIT_MODULES else []
            if not ids:
                whole.append((module, [module]))
                continue
            cap = SPLIT_MODULES[module]
            parts = min(len(ids), max(self.workers, -(-len(ids) // cap) if cap else 0))
            split += [(f"{module}.part{part + 1}of{parts}", ids[part::parts]) for part in range(parts)]
        return split + whole

    # -- the gate slot (sd:1541, sd:1996) ------------------------------------------------------------------

    def take_slot(self) -> None:
        """Hold one of the machine's `SD_GATE_SLOTS` gate slots until this process ends.

        A slot is a kernel lock on an open file, which the kernel drops with the last copy of the descriptor, so
        a dead holder frees its slot and no waiter judges one dead (#1195 review). `sd_gate_slots.py wait` locks
        one of the descriptors it inherits; this process keeps that one, and no child but the helper gets it.
        """
        text = os.environ.get("SD_GATE_SLOTS") or "0"
        slots = number(text, -1)
        if slots < 0:
            raise Refused(f"error: SD_GATE_SLOTS must be a non-negative integer (got '{text}')")
        if slots == 0 or in_ci():
            return
        where = answer([self.python, str(SLOTS_HELPER), "directory"])
        files: list[int] = []
        try:
            os.makedirs(where, exist_ok=True)
            for index in range(slots):
                files.append(os.open(f"{where}/slot.{index + 1}.lock", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o666))
        except OSError as error:
            for descriptor in files:
                os.close(descriptor)
            say(f"warning: cannot open the slot files under {where or 'the gate slot directory'} ({error}); "
                "running without the gate cap")
            return
        self.waiter = subprocess.Popen(
            [self.python, str(SLOTS_HELPER), "wait", "--pid", str(os.getpid()), "--ppid", str(self.launcher),
             "--dir", where, *map(str, files)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, pass_fds=files)
        printed, _ = self.waiter.communicate()
        code = self.waiter.returncode
        taken = number(printed.decode(errors="replace").strip(), slots) if code == 0 else slots
        for index, descriptor in enumerate(files):
            if index != taken:
                os.close(descriptor)
        # The watchdog starts with the shards, so an orphaned waiter stops here: the helper looks before each
        # attempt, and this process once more with the slot held.
        if code == 3 or (self.launcher != 1 and os.getppid() != self.launcher):
            raise Refused(LAUNCHER_EXITED)
        if code == 4:  # sd:13887: the helper's wait is bounded, so a foreground run refuses rather than hangs
            raise Refused("error: no gate slot came free in time, so no test ran; a run again from this checkout "
                          "within 30 minutes takes back its place in the queue")
        if taken >= slots:
            raise Refused(f"error: the gate slot helper failed (exit {code})")
        self.slot = files[taken]
        with contextlib.suppress(OSError):  # a hint for a reader; the lock is the evidence
            pathlib.Path(where, f"slot.{taken + 1}.lock").write_text(f"{os.getpid()}\n", encoding="utf-8")
        self.env["SD_GATE_POOL_SIZE"] = str(slots)

    # -- the header and the footer (sd:1407, sd:2080) ------------------------------------------------------

    def tree_content(self) -> str:
        """The working tree's id, untracked files in and ignored ones out, through a scratch copy of the index.

        Two edits of one dirty file have one dirty count and two ids; read again at the end, it shows an edit
        made while the shards ran. The copy's assume-unchanged and skip-worktree flags go first: `add` skips such
        a file, which the tests still read. One flag per call: given both, git 2.54 cleared only one.
        """
        index = git("rev-parse", "--path-format=absolute", "--git-path", "index")
        if self.head == "unknown" or index is None:
            return "unknown"
        try:
            with tempfile.TemporaryDirectory() as scratch:
                copy = os.path.join(scratch, "index")
                with contextlib.suppress(FileNotFoundError):
                    shutil.copyfile(os.fsdecode(index).rstrip("\n"), copy)
                env = {**os.environ, "GIT_INDEX_FILE": copy}
                for flag in ("--no-assume-unchanged", "--no-skip-worktree"):
                    paths = git("ls-files", "-z", "--deduplicate", env=env)
                    if paths is None or git("update-index", "-z", flag, "--stdin", env=env, given=paths) is None:
                        return "unknown"
                tree = git("write-tree", env=env) if git("add", "-A", env=env) is not None else None
        except OSError:
            return "unknown"
        return (tree or b"unknown").decode().strip()

    def header(self) -> None:
        """Name the tree this run imports, before the first test: a traceback quotes the file as it is now."""
        head = git("rev-parse", "HEAD")
        self.head = head.decode().strip() if head else "unknown"
        dirty = len((git("status", "--porcelain") or b"").splitlines()) if head else "unknown"
        say(f"run-tests: start head={self.head} dirty={dirty} content={self.tree_content()} pid={os.getpid()} "
            f"at={utc_now()}")

    def footer(self, status: int) -> None:
        """The header's other end, once: the same pid and head, with the exit."""
        if self.head:
            content, head, self.head = self.tree_content(), self.head, ""
            say(f"run-tests: end head={head} content={content} pid={os.getpid()} exit={status} at={utc_now()}")

    # -- the shards ----------------------------------------------------------------------------------------

    def start_watchdog(self) -> None:
        """Fork `watch` as the leader of the group every shard joins, so one `killpg` reaches them all and no
        name pattern is needed: another worktree's run has the same names."""
        runner = os.getpid()
        # Blocked over the fork: a signal the child took before it reset its handlers would run this run's cleanup.
        mask = signal.pthread_sigmask(signal.SIG_BLOCK, SIGNALS)
        self.group = os.fork()
        if self.group == 0:
            try:
                os.setpgid(0, 0)
                if self.slot is not None:
                    os.close(self.slot)
                for signum in SIGNALS:
                    signal.signal(signum, signal.SIG_DFL)
                signal.pthread_sigmask(signal.SIG_SETMASK, mask)
                watch(runner, self.launcher)
            finally:
                os._exit(0)
        with contextlib.suppress(OSError):  # both sides set it, so it stands before the first shard joins
            os.setpgid(self.group, self.group)
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)

    def stop_watchdog(self) -> None:
        watchdog, self.group = self.group, 0
        with contextlib.suppress(ProcessLookupError):
            os.kill(watchdog, signal.SIGTERM)
        os.waitpid(watchdog, 0)

    def environment_of(self, shard: str) -> dict[str, str]:
        """`self.env`, with the paths `SHARD_PATHS` gives this shard's suite in place of the coverage hook."""
        env = {**self.env, "SD_SHARD_PID_FILE": str(self.work / f"{shard}.pid")}
        paths = next((paths for prefix, paths in SHARD_PATHS.items() if shard.startswith(prefix)), None)
        if paths is not None:
            del env["SD_COVERAGE_PROCESS_START"], env["PYTHONPATH"]
            entries = [*(str(ROOT / path) for path in paths), os.environ.get("PYTHONPATH", "")]
            if any(entries):
                env["PYTHONPATH"] = os.pathsep.join(filter(None, entries))
        return env

    def limit(self) -> int:
        """How many shards may run now (`shard_limit`); call with `room` held.

        Read again every `GATES_EVERY` seconds, so a gate that comes while this run is wide finds it at its
        share once the shards over it end, and a gate that leaves frees its share to this run.
        """
        if self.lone <= self.workers:
            return self.workers
        if time.monotonic() >= self.ask_at:
            count = number(answer([self.python, "-c", GATES, str(SLOTS_HELPER.parent)], quiet=True,
                                  timeout=GATES_EVERY), -1)
            self.gates = None if count < 0 else count
            self.ask_at = time.monotonic() + GATES_EVERY
        limit = shard_limit(self.workers, self.lone, self.gates)
        if limit > self.workers and not self.widened:
            self.widened = True
            say(f"test runner: no other gate holds a slot: up to {limit} shards at once")
        return limit

    def run_shard(self, shard: str, names: list[str]) -> int:
        """`start_shard` once there is room under `limit` for one more."""
        with self.room:
            while not self.stopping and self.running >= self.limit():
                self.room.wait(1)  # a shard that ends wakes this sooner; a second is how late a stop is seen
            self.running += 1
        try:
            return self.start_shard(shard, names)
        finally:
            with self.room:
                self.running -= 1
                self.room.notify_all()

    def start_shard(self, shard: str, names: list[str]) -> int:
        """Run one shard into its own log, between its start and end lines, and return its exit code.

        The start line labels what follows: unittest prints its `Ran` line last (sd:2080). Below the daemon and
        the sessions locally (sd:1955).
        """
        priority = [] if in_ci() else ["nice", "-n", "10"]
        argv = [*priority, self.python, "-m", "coverage", "run", "--parallel-mode", str(self.work / "shard_main.py"),
                *names]
        try:
            with open(self.work / f"{shard}.log", "ab", buffering=0) as log:
                started = time.monotonic()
                with self.starting:
                    if self.stopping:
                        return 1
                    log.write(f"shard {shard}: start\n".encode())
                    self.unfinished.append(shard)
                    child = subprocess.Popen(argv, env=self.environment_of(shard), stdin=subprocess.DEVNULL,
                                             stdout=log, stderr=subprocess.STDOUT, process_group=self.group)
                code = child.wait()
                status = code if code >= 0 else 128 - code
                seconds = int(time.monotonic() - started)
                log.write(f"\nshard {shard}: {seconds}s exit={status}\n".encode())
        except (OSError, subprocess.SubprocessError) as error:
            say(f"error: shard {shard} did not run: {error}")
            return 1
        self.unfinished.remove(shard)
        self.finished.append((seconds, shard, status))
        return status

    # -- the log and the publish ---------------------------------------------------------------------------

    def slowest_tests(self) -> list[str]:
        rows: list[tuple[float, str]] = []
        for record in self.work.glob("*.pid.seconds"):
            for line in record.read_text(encoding="utf-8", errors="replace").splitlines():
                seconds, _, test = line.partition(" ")
                with contextlib.suppress(ValueError):  # a killed shard leaves a partial last line
                    rows.append((float(seconds), test))
        rows.sort(key=lambda row: (-row[0], row[1]))
        return [f"  {seconds:.1f}s {test}" for seconds, test in rows[:SLOWEST]]

    def assemble(self, first: str, shards: list[tuple[str, list[str]]]) -> tuple[bytes, bool]:
        """The run's log in a stable order, and whether a test called the real `gh`; raises `OSError`.

        The log is evidence: `make test` reads it to decide whether a test was skipped, so a shard log that
        cannot be read is a run with nothing to publish. The `slowest` rows are indented, so no `^shard` parse
        reads one as an end line (sd:3487).
        """
        parts = [f"{first}test runner: workers={self.workers} shards={len(shards)}\n".encode()]
        parts += [(self.work / f"{name}.log").read_bytes() for name, _ in shards]
        rows = [f"  shard {name}: {seconds}s exit={status}"
                for seconds, name, status in sorted(self.finished, key=lambda row: (-row[0], row[1]))[:SLOWEST]]
        parts.append("\n".join(["", "slowest shards:", *rows, "", "slowest tests:", *self.slowest_tests(), ""])
                     .encode(errors="replace"))
        calls = self.work / "gh-calls"
        called = calls.exists()
        if called:
            parts.append(b"\nreal gh calls: each test below must put its own gh stub first on PATH\n")
            parts += [b"  " + line + b"\n" for line in calls.read_bytes().splitlines()]
        return b"".join(parts), called

    def publish(self, log: bytes) -> bool:
        """Put this run's results at the repo root; False when a step failed, each of which is tried.

        The old data goes here, not at the start, so the destructive step lands when this run's data is complete.
        """
        whole = True
        for old in [ROOT / ".coverage", *ROOT.glob(".coverage.*")]:
            try:
                old.unlink(missing_ok=True)
            except OSError as error:
                whole = False
                say(f"error: {error}")
        for data in list(self.work.glob(".coverage.*")):
            try:
                shutil.move(data, ROOT / data.name)
            except OSError as error:
                whole = False
                say(f"error: {error}")
        try:
            (ROOT / "unittest-output.log").write_bytes(log)
        except OSError as error:
            whole = False
            say(f"error: {error}")
        return whole

    # -- the run -------------------------------------------------------------------------------------------

    def run(self) -> int:
        self.python = test_python()
        self.workers, self.lone = worker_count(self.python)
        self.env = self.shard_environment()
        modules = test_modules()
        if not modules:
            raise Refused("error: no test modules found under tests/")
        modules, first = self.select(modules)
        shards = self.plan(modules)
        (self.work / "shard_main.py").write_text(SHARD_MAIN, encoding="utf-8")
        self.take_slot()
        if self.slot is None and not number(os.environ.get("SD_GATE_POOL_SIZE") or "", 0):
            self.lone = self.workers  # under no gate's slot, as with the cap lifted by hand: the count as it was
        self.header()
        self.start_watchdog()
        with concurrent.futures.ThreadPoolExecutor(self.lone) as pool:
            failed = any(list(pool.map(self.run_shard, *zip(*shards, strict=True))))
        try:
            log, called = self.assemble(first, shards)
        except OSError as error:
            raise Refused(f"error: could not assemble this run's log under {self.work}; nothing was published. "
                          f"({error})") from error
        # The watchdog stands until here: a launcher that dies during the assembly leaves an orphan, and one that
        # published would write over the last complete run. From here on a signal would leave the root with half of
        # one run and half of another, so none is taken. SIGKILL cannot be masked.
        self.stop_watchdog()
        for signum in SIGNALS:
            signal.signal(signum, signal.SIG_IGN)
        published = self.publish(log)
        try:
            emit(1, log)
        except OSError as error:
            say(f"warning: could not print the run log: {error}")
        if not published:
            raise Refused(f"error: could not publish this run's results to {ROOT}; the files there are not this run's.")
        return int(failed or called)

    def stop(self) -> None:
        """Start no further shard and end the ones that run."""
        self.stopping = True
        with self.starting:
            group = self.group
        if group:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(group, signal.SIGTERM)

    def cleanup(self, status: int) -> None:
        self.stop()
        if self.waiter is not None and self.waiter.poll() is None:
            self.waiter.terminate()
        shutil.rmtree(self.work, ignore_errors=True)
        if self.slot is not None:
            os.close(self.slot)
            self.slot = None
        self.footer(status)

    def on_signal(self, _signum: int, _frame: object) -> None:
        """End an interrupted run: publish nothing, name each shard that had not finished (sd:3414) and show its
        log's tail with a dump of its threads (sd:10991), so a gate cut off at its timeout says which test hung."""
        for signum in SIGNALS:
            signal.signal(signum, signal.SIG_IGN)
        self.stopping = True
        say("error: test run interrupted; shard processes terminated.")
        with self.starting:
            unfinished = list(self.unfinished)
        asked = False
        for shard in unfinished:
            with contextlib.suppress(OSError, ValueError):
                pid = int((self.work / f"{shard}.pid").read_text(encoding="utf-8"))
                # Only while it is in the shards' group: a pid that just came free may be a stranger's.
                if self.group and os.getpgid(pid) == self.group:
                    os.kill(pid, signal.SIGUSR1)
                    asked = True
        if asked:
            time.sleep(1)  # the dump is written in the shard's signal handler
        for shard in unfinished:
            with contextlib.suppress(OSError):
                start, *rest = (self.work / f"{shard}.log").read_text(encoding="utf-8", errors="replace").splitlines()
                say("\n".join([start, *(f"  | {line}" for line in rest[-60:])]))
        self.cleanup(143)
        os._exit(143)


def main() -> int:
    os.chdir(ROOT)
    try:
        runner = Runner()
    except OSError as error:
        say(f"error: cannot create a temporary directory for test shards ({error})")
        return 1
    for signum in SIGNALS:
        signal.signal(signum, runner.on_signal)
    status = 1
    try:
        status = runner.run()
    except Refused as refusal:
        say(str(refusal))
    except OSError as error:  # such as a full disk: a line `sd_ship_review` reads as the runner's fault, not a test's
        say(f"error: the test run stopped: {error}")
    finally:
        runner.cleanup(status)
    return status


if __name__ == "__main__":
    sys.exit(main())
