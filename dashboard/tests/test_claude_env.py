"""The one `claude -p` line Chat and File issue run, and its bounded runner (`claude_env.command`, `claude_env.model`).

`claude` is a shell double named by `CLAUDE_BIN`, which journals its argv, its stdin and the token it saw, then prints
the reply the test set. `HOME` is a disposable folder, so the operator's own `~/.config/shell/env.sh` is never sourced
and no test reaches claude.
"""

from __future__ import annotations

import os
import signal
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from sd_dashboard import claude_env
from sd_db.testing import patience
from support import bound_from

DOUBLE = """#!/bin/sh
printf '%s\\n' "$@" > "$DOUBLE_DIR/argv"
cat > "$DOUBLE_DIR/stdin"
printf '%s' "${DOUBLE_TOKEN-unset}" > "$DOUBLE_DIR/token"
pwd -P > "$DOUBLE_DIR/cwd"
if [ -f "$DOUBLE_DIR/escape" ]; then
  perl -e 'use POSIX; setsid(); sleep 120' & echo $! > "$DOUBLE_DIR/escaped.new"; mv "$DOUBLE_DIR/escaped.new" "$DOUBLE_DIR/escaped"
fi
if [ -f "$DOUBLE_DIR/stall" ]; then sleep 2; fi
if [ -f "$DOUBLE_DIR/hang" ]; then sleep 120 & echo $! > "$DOUBLE_DIR/pid.new"; mv "$DOUBLE_DIR/pid.new" "$DOUBLE_DIR/pid"; wait; fi
cat "$DOUBLE_DIR/reply"
exit "$(cat "$DOUBLE_DIR/exit" 2>/dev/null || echo 0)"
"""
#: The double's hang and escape outlast every bound below at the most `patience` grows it (sd:6158). Each pid file
#: appears whole, with `escaped` before `pid`; `hung` counts a run's bound from `pid` (sd:6299). `stall` delays the hang.


class TheRun(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.double, self.home = root / "double", root / "home"
        self.double.mkdir()
        self.home.mkdir()
        claude = root / "claude"
        claude.write_text(DOUBLE)
        claude.chmod(0o755)
        (self.double / "reply").write_text("An answer\n")
        environment = patch.dict(os.environ, {"CLAUDE_BIN": str(claude), "DOUBLE_DIR": str(self.double), "HOME": str(self.home)})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("DOUBLE_TOKEN", None)
        self.addCleanup(self.reap)

    def reap(self):
        for name in ("pid", "escaped"):
            try:
                os.kill(int((self.double / name).read_text()), signal.SIGKILL)
            except (OSError, ValueError):
                pass

    def times_out(self):
        """The double hangs, and the run's bound counts from its child's pid file (sd:6299)."""
        (self.double / "hang").write_text("")
        with bound_from(claude_env, self.double / "pid"), patch.object(claude_env, "MODEL_TIMEOUT", 1):
            began = time.monotonic()
            with self.assertRaisesRegex(TimeoutError, "gave no answer in 1 s"):
                claude_env.model("a question")
            self.assertLess(time.monotonic() - began, patience(10))

    def assert_gone(self):
        path = self.double / "pid"
        self.assertTrue(path.exists(), "the double never reached its hang, so it wrote no pid file")
        deadline = time.monotonic() + patience(2)
        while time.monotonic() < deadline:
            try:
                os.kill(int(path.read_text()), 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        self.fail("the model's child outlived the timeout")

    def test_the_text_goes_on_stdin_and_the_run_has_no_tools(self):
        self.assertEqual(claude_env.model("$(touch pwned) `id`"), "An answer\n")
        argv = (self.double / "argv").read_text().split("\n")[:-1]
        self.assertEqual(argv, ["-p", "--model", "sonnet", "--restricted", "--strict-mcp-config", "--tools", "",
                                "--no-session-persistence"])
        self.assertEqual((self.double / "stdin").read_text(), "$(touch pwned) `id`")

    def test_the_token_is_sourced_from_env_sh_on_the_same_line(self):
        (self.home / ".config" / "shell").mkdir(parents=True)
        (self.home / ".config" / "shell" / "env.sh").write_text("export DOUBLE_TOKEN=from-env-sh\necho noise\n")
        self.assertEqual(claude_env.model("a question"), "An answer\n")
        self.assertEqual((self.double / "token").read_text(), "from-env-sh")

    def test_a_failed_run_names_its_last_line(self):
        (self.double / "exit").write_text("1")
        (self.double / "reply").write_text("noise\nNot logged in\n")
        with self.assertRaisesRegex(RuntimeError, "claude -p exited 1: Not logged in"):
            claude_env.model("a question")

    def test_a_timeout_whose_group_kill_is_refused_still_ends_the_run(self):
        # sd:7900: macOS or a sandbox answers EPERM to killpg; the run's own process is killed instead.
        with patch.object(claude_env.os, "killpg", side_effect=PermissionError(1, "Operation not permitted")):
            self.times_out()

    def test_a_run_slow_to_reach_its_hang_still_loses_its_child(self):
        # sd:6299: under load the double reached its hang after the 1 s bound; the stall makes that certain.
        (self.double / "stall").write_text("")
        self.times_out()
        self.assert_gone()

    def test_a_descendant_that_left_the_group_does_not_hold_the_timeout(self):
        # It keeps the run's stdout and stderr open past the group kill; the runner stops reading them.
        (self.double / "escape").write_text("")
        with patch.object(claude_env, "REAP_TIMEOUT", 1):
            self.times_out()
        self.assertTrue((self.double / "escaped").exists(), "the double left no descendant")


if __name__ == "__main__":
    unittest.main()
