"""Every entrypoint finds the helper modules it imports, outside the test package's path (sd:11310).

The helpers moved from bin/ to lib/sd_pack. `tests/__init__.py` puts both
folders on `sys.path`, so a test that imports an entrypoint's module finds
them whatever the entrypoint sets itself: the suite hid a script that still
named bin/ alone (`.github/scripts/nightly-full-run.py`, every nightly run a
ModuleNotFoundError). This runs each one as its interpreter would, in a
clean child: `-I`, no `PYTHONPATH`, the script's own folder first, its top
level run under another name so its `main` does not start. Then each helper
module its source imports, at any depth, must be found on the path it set.
"""

from __future__ import annotations

import ast
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

from tests.clean_env import clean_environment

ROOT = pathlib.Path(__file__).resolve().parents[1]
HELPERS = ROOT / "lib" / "sd_pack"
#: Trees that hold no entrypoint of their own: the suites and the helpers themselves.
SKIP = ("tests/", "dashboard/tests/", "lib/sd_pack/", "lib/sd_db/", "docs/")

PROBE = """
import importlib.util, json, runpy, sys
path, names = sys.argv[1], json.loads(sys.argv[2])
sys.argv = [path]
sys.path.insert(0, path.rpartition("/")[0])
try:
    runpy.run_path(path, run_name="sd_entrypoint_probe")
except SystemExit:
    pass
print(json.dumps(sorted(name for name in names if importlib.util.find_spec(name) is None)))
"""


def helper_names() -> set[str]:
    return {path.stem for path in HELPERS.glob("*.py")}


def entrypoints() -> list[pathlib.Path]:
    """Every tracked Python script outside the suites: a `.py` under `.github/scripts/`, or a file whose
    first line runs python."""
    tracked = subprocess.run(["git", "ls-files", "-z", "--deduplicate"], cwd=ROOT, capture_output=True, text=True,
                             env=clean_environment(), check=True).stdout.split("\0")
    found = []
    for relative in filter(None, tracked):
        if relative.startswith(SKIP):
            continue
        path = ROOT / relative
        if not path.is_file() or path.is_symlink():
            continue
        try:
            head = path.read_bytes()[:64]
        except OSError:
            continue
        if (relative.startswith(".github/scripts/") and relative.endswith(".py")) or \
                (head.startswith(b"#!") and b"python" in head.split(b"\n", 1)[0]):
            found.append(path)
    return found


def imported(path: pathlib.Path, names: set[str]) -> list[str]:
    """The helper modules `path` imports anywhere: `import`, `from`, `importlib.import_module("...")`."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    seen = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            seen.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            seen.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "import_module" and node.args \
                and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
            seen.add(node.args[0].value.split(".")[0])
    return sorted(seen & names)


class EntrypointImports(unittest.TestCase):
    def test_the_scan_reaches_the_scripts_that_import_helpers(self):
        """A scan that found nothing would pass everything: it must reach bin/, hooks/ and .github/scripts/."""
        names = helper_names()
        reached = {str(path.relative_to(ROOT)) for path in entrypoints() if imported(path, names)}
        for expected in ("bin/sd", "bin/sd-ship", "hooks/commit-msg", ".github/scripts/nightly-full-run.py"):
            self.assertIn(expected, reached)

    def test_each_entrypoint_finds_the_helpers_it_imports_on_its_own_path(self):
        names = helper_names()
        home = tempfile.mkdtemp(prefix="sd-entrypoint-home-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        environment = {"PATH": "/usr/bin:/bin", "HOME": home}
        for path in entrypoints():
            wanted = imported(path, names)
            if not wanted:
                continue
            relative = str(path.relative_to(ROOT))
            with self.subTest(entrypoint=relative):
                done = subprocess.run([sys.executable, "-I", "-c", PROBE, str(path), json.dumps(wanted)],
                                      cwd=ROOT, env=environment, stdin=subprocess.DEVNULL,
                                      capture_output=True, text=True, timeout=60, check=False)
                self.assertEqual(done.returncode, 0, done.stderr[-2000:])
                missing = json.loads(done.stdout.strip().splitlines()[-1])
                self.assertEqual(missing, [], f"{relative} imports {missing}, not on the path it sets")


if __name__ == "__main__":
    unittest.main()
