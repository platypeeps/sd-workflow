"""Git fixtures built once per test process and copied for each test (pack sd:13611).

A suite whose `setUp` runs ten git children to build the same repositories
for every test spends most of its fixture time there. `template` builds them
once per process, on first use, and `copy_template` gives each test its own
copy, so nothing one test does reaches another or the template.

Lazy, not `setUpModule` or `setUpClass`: `.github/scripts/run-tests.py`
refuses those in a module it splits by test id, and each shard process
builds its own template on its first test.
"""

from __future__ import annotations

import atexit
import pathlib
import shutil
import tempfile
from collections.abc import Callable

_TEMPLATES: dict[str, pathlib.Path] = {}


def template(key: str, build: Callable[[pathlib.Path], None]) -> pathlib.Path:
    """The directory `build` filled, built on the first call for `key` in this process."""
    if key not in _TEMPLATES:
        directory = pathlib.Path(tempfile.mkdtemp(prefix="sd-git-template-")).resolve()
        atexit.register(shutil.rmtree, directory, True)
        build(directory)
        _TEMPLATES[key] = directory
    return _TEMPLATES[key]


def recorded_paths(root: pathlib.Path) -> list[pathlib.Path]:
    """The files under `root` where git wrote an absolute path at build time.

    A repository's `config` (a `url.<path>.insteadOf`, a remote URL), a
    linked worktree's `.git` file, and the `gitdir` file in the main
    repository's admin folder for that worktree. Each top-level entry of
    `root` is a checkout, a linked worktree or a bare repository.
    """
    found = []
    for entry in sorted(root.iterdir()):
        dot_git = entry / ".git"
        if dot_git.is_file():
            found.append(dot_git)
        elif dot_git.is_dir():
            found.append(dot_git / "config")
            found.extend(sorted((dot_git / "worktrees").glob("*/gitdir")))
        elif (entry / "HEAD").is_file() and (entry / "config").is_file():
            found.append(entry / "config")
    return [path for path in found if path.is_file()]


def copy_template(source: pathlib.Path, target: pathlib.Path) -> None:
    """`source`'s entries into the existing `target`, every recorded path moved from `source` to `target`.

    The copy has new inodes and times; a template with tracked files needs
    an `update-index --refresh` after this, one with an empty index does not.
    """
    shutil.copytree(source, target, symlinks=True, dirs_exist_ok=True)
    old, new = str(source).encode(), str(target).encode()
    for path in recorded_paths(target):
        data = path.read_bytes()
        if old in data:
            path.write_bytes(data.replace(old, new))
