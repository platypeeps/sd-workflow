"""`sd ... | head` ends quietly once the reader closes the pipe (sd:10987)."""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import unittest

from tests.clean_env import clean_environment

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


class ClosedReader(unittest.TestCase):
    def test_a_closed_pipe_prints_no_traceback_and_exits_as_sigpipe_would(self) -> None:
        """The reader is gone before `sd` writes, so its exit flush meets EPIPE: Python printed
        `BrokenPipeError` under the head's output. `--help` reads no database."""
        reader, writer = os.pipe()
        os.close(reader)
        try:
            done = subprocess.run([sys.executable, str(REPO_ROOT / "bin" / "sd"), "--help"], stdout=writer,
                                  stderr=subprocess.PIPE, text=True, timeout=60, check=False,
                                  env=clean_environment())
        finally:
            os.close(writer)
        self.assertEqual((done.returncode, done.stderr), (141, ""))


if __name__ == "__main__":
    unittest.main()
