"""Every test run gets a temp dir of its own, inside the one it was started with (sd:3032), or on the hub's RAM disk.

A gate start reaps day-old leftovers from the temp dir, so a suite that starts a gate outside the gate reaped the
operator's real `$TMPDIR`, and the reaper's stderr line broke `test_rule_registry` leg d's `-v` verdicts. Set here,
`TMPDIR` reaches every module this package loads and every child they start; a child that imports the package
nests its own. A killed run leaves its folder behind; its name holds the run's pid, so `OWNED` in `lib/sd_pack/sd_tmpdisk.py`
removes it once that pid is gone, never while the run lives.

`SD_LANE_ROOT` points into that folder too: a review a fixture finishes in-process is held in the lane folder until
its save (sd:3340), and the operator's real lane root is no place for a fixture's files. A test of how the lane root
resolves passes its own environment.

Git reads no global or system config here either (sd:6386): a satellite's global `fetch.prune=true` failed a fixture's
fetch on every run. A test that needs a config of its own, such as a hostile one, patches the variables itself.
"""

import atexit
import importlib.util
import os
import shutil
import sys
import tempfile
import types

from tests.clean_env import GIT_ISOLATION


def _tmpdisk() -> types.ModuleType:
    """`lib/sd_pack/sd_tmpdisk.py`, the one RAM-disk probe the gate uses too (sd:7557); loaded by path, so `bin/` stays
    off `sys.path` here, and once: a test that patches it patches what this package read."""
    if "sd_tmpdisk" not in sys.modules:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        # `bin/` first, then `lib/sd_pack/`, where the helper modules moved (sd:11310).
        path = next((path for path in (os.path.join(root, "lib", "sd_pack", "sd_tmpdisk.py"),
                                       os.path.join(root, "lib", "sd_pack", "sd_tmpdisk.py")) if os.path.isfile(path)),
                    os.path.join(root, "lib", "sd_pack", "sd_tmpdisk.py"))
        spec = importlib.util.spec_from_file_location("sd_tmpdisk", path)
        assert spec is not None and spec.loader is not None, path
        sys.modules["sd_tmpdisk"] = module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return sys.modules["sd_tmpdisk"]


def _gate_slots() -> types.ModuleType:
    """`lib/sd_pack/sd_gate_slots.py`, loaded by path as `_tmpdisk` loads its module."""
    if "sd_gate_slots" not in sys.modules:
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib", "sd_pack",
                            "sd_gate_slots.py")
        spec = importlib.util.spec_from_file_location("sd_gate_slots", path)
        assert spec is not None and spec.loader is not None, path
        sys.modules["sd_gate_slots"] = module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return sys.modules["sd_gate_slots"]


# A run no holder started takes a gate slot for its whole life, before `HOME` moves, so it queues in the
# machine's own slot folder (sd:13991); its children inherit the holder's `SD_GATE_SLOTS=0`.
_GATE_SLOT = _gate_slots().hold_for_tests(os.environ, sys.stderr, "tests: " + " ".join(sys.argv)[:200])

# On the hub's RAM disk when it is ready, else the inherited temp dir, as before (sd:7557); off it when the
# disk refuses the folder after the probe (sd:11002).
os.environ["TMPDIR"] = _tmpdisk().placed(lambda place: tempfile.mkdtemp(prefix=f"sd-tests-{os.getpid()}-", dir=place),
                                         _tmpdisk().temporary(), tempfile.gettempdir())
tempfile.tempdir = None
os.environ["SD_LANE_ROOT"] = os.path.join(os.environ["TMPDIR"], "lanes")
atexit.register(shutil.rmtree, os.environ["TMPDIR"], ignore_errors=True)

os.environ.update(GIT_ISOLATION)

# `HOME` and the XDG roots point into that folder too (sd:6403): the database, `hub.json` and the registry resolve
# under `$HOME`, so a test that opened the default database read the operator's live one, and on a satellite the
# hub's over the tailnet, where a hub refresh mid-run failed 356 tests with a build mismatch.
for _name, _relative in (("HOME", "home"), ("XDG_CONFIG_HOME", "home/.config"),
                         ("XDG_DATA_HOME", "home/.local/share"), ("XDG_STATE_HOME", "home/.local/state")):
    os.environ[_name] = os.path.join(os.environ["TMPDIR"], _relative)
    os.makedirs(os.environ[_name], exist_ok=True)

# The system config is that folder's too, with a synthetic privacy-pattern file (sd:6432): unset, the temp `HOME` hid
# the operator's file and five body checks failed; set, tests read the real patterns. No suite needs the real ones.
os.environ["SYSTEM_TOOLS_CONFIG"] = os.path.join(os.environ["XDG_CONFIG_HOME"], "system")
os.makedirs(os.environ["SYSTEM_TOOLS_CONFIG"], exist_ok=True)
with open(os.path.join(os.environ["SYSTEM_TOOLS_CONFIG"], "privacy-patterns"), "w", encoding="utf-8") as _patterns:
    _patterns.write("secret-host\\.example\\.test\n")

# `sd_db` is this checkout's `lib/` and nothing is installed (sd:3280). On the path here and in
# `PYTHONPATH`, so a module that imports it at the top, and a child's `sitecustomize` shim, read the
# commit under test; `bin/` entrypoints put `lib/` first themselves.
LIB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib")
if LIB not in sys.path:
    sys.path.insert(0, LIB)
if LIB not in os.environ.get("PYTHONPATH", "").split(os.pathsep):
    os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, (LIB, os.environ.get("PYTHONPATH"))))
