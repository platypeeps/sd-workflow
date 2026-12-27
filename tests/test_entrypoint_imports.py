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

# A library change breaks this census and names no path of it: about 1 s or less, so the precheck runs it (sd:15960).
# select-tests: always-run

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


def probe(path: pathlib.Path, wanted: list[str], env: dict[str, str]) -> subprocess.CompletedProcess:
    """Run `path` in a clean child, as PROBE says. `-B`: the imports it makes write no bytecode into the
    checkout (sd:13835)."""
    return subprocess.run([sys.executable, "-I", "-B", "-c", PROBE, str(path), json.dumps(wanted)],
                          cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=60, check=False)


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
                done = probe(path, wanted, environment)
                self.assertEqual(done.returncode, 0, done.stderr[-2000:])
                missing = json.loads(done.stdout.strip().splitlines()[-1])
                self.assertEqual(missing, [], f"{relative} imports {missing}, not on the path it sets")

    def test_the_probe_writes_no_bytecode_beside_the_modules_it_imports(self):
        """sd:13835: the probe imported each entrypoint's helpers with bytecode on, so a run left
        `__pycache__` folders in the checkout."""
        folder = pathlib.Path(tempfile.mkdtemp(prefix="sd-entrypoint-probe-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        (folder / "helper_mod.py").write_text("VALUE = 1\n", encoding="utf-8")
        (folder / "tool").write_text("#!/usr/bin/env python3\nimport helper_mod\n", encoding="utf-8")
        done = probe(folder / "tool", ["helper_mod"], {"PATH": "/usr/bin:/bin", "HOME": str(folder)})
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["helper_mod.py", "tool"])


if __name__ == "__main__":
    unittest.main()
