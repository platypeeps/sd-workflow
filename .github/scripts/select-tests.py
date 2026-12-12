#!/usr/bin/env python3
"""Pick the test modules a set of changed files needs, or say the suite does.

`make check CHANGED="<paths>"` hands its paths to `run-tests.sh`, which asks
this script what to run. It prints either the one line `full`, meaning run
every module, or the module names to run, one per line. Without `CHANGED` the
script is never asked and the full suite runs, which is sd:10 criterion 16:
the fast path is an argument, and the full suite stays the default.

Every doubt resolves to running more, never less:

* A path the full suite must answer for selects `full`: the `Makefile`,
  anything under `.github/` or `lib/sd_db/`, `lib/_build.py`,
  `lib/pyproject.toml`, `lib/sd_pack/sd_lib.py`, what decides the
  gate's scope (`bin/sd-check`, `lib/sd_pack/sd_check_scope.py`), the Python and
  dependency configuration, the
  installer (its coverage gate needs the whole suite), and anything under
  `tests/` or `dashboard/tests/` that is not a test module, such as the
  coverage `sitecustomize`.
* A path no test module names selects `full`. So does a path outside the
  checkout, a directory, and a path that names more than half the modules
  outside the always-run set: that file is shared, and a fast path that runs
  most of the suite without its coverage gate is a slower full run that
  proves less.
* An empty list of paths selects `full`. `CHANGED=` and `CHANGED="   "` are
  what an operator produces by accident, from a diff that came back empty or
  failed, and a narrowed run that skips the coverage gates is the wrong answer
  to "I changed nothing I can name".
* The always-run set runs on every fast path. It is the cheap whole-tree
  greps, each a second or two: line caps, shell placement, retired names,
  verbs, workflow policy, the governed pathspec, the form every call to
  git's index lister declares, the `sd_db` import gateway, citation-free
  live docs and the guarded `killpg` (sd:12838): a whole-tree module under
  5 s belongs here, since the lane gate meets it anyway. The slow whole-tree modules (code health,
  suite shape, the root walk) left it when the lane gate took this path
  (sd:11313): a narrowed gate skips them, and the nightly full run is what
  answers for them. A `.md` path selects the citation sweep. The set is not
  written here. A module that
  walks the tree declares it, with `ALWAYS_RUN_MARKER` on a line of its own,
  and this script greps for that -- so a whole-tree module joins the set by
  existing rather than by being remembered. It was a hand-typed tuple of nine
  names until sd:1389, and a whole-tree grep of cut symbols was not one of
  them. If no module carries the marker the set has drifted and the
  answer is `full`.

A test module is selected when its source names the changed path, its file
name, or its module stem, as a whole token. A change under `bin/` or
`dashboard/` also selects the tests that name any file there that imports
it, followed to a fixed point. The closure parses each Python source with
`ast` and resolves each import to the files it may load, so every form
counts: `import a.b`, `import a as b`, a parenthesized or
backslash-continued list, and an import inside a function or a `try`
(sd:11313 review: a regex read only the first line of `from . import
(...)`). A line that reads like an import of the changed stem counts too:
it is how a module holding a child script in a string reaches its imports,
which `ast` cannot see. A Python source there that does not parse selects
`full`, and so does any other file that reads like an import of the changed
stem: the closure cannot follow what it cannot read.

No import reaches a hyphenated `bin/` tool: `import sd-pr-state` is not
something Python can say, and such a tool is loaded by a `SourceFileLoader`
from a name held in a string. So a hyphenated tool is selected by the tests
that write its name and by nothing else. A test that reaches a file without
naming it -- a walk of a whole directory, a script reached through another
script -- is not selected unless it is in the always-run set. That is the
price of a fast path, and it is why the nightly full run exists (sd:11313),
and why CI never runs this.
"""

from __future__ import annotations

import ast
import pathlib
import re
import sys

FULL = "full"

#: What a module writes, on a line of its own, to say it reads the whole tree
#: and so cannot be narrowed away. Anchored to the start of a line, so a test
#: that quotes the marker inside a string does not thereby join the set.
ALWAYS_RUN_MARKER = "# select-tests: always-run"
ALWAYS_RUN_PATTERN = re.compile(
    rf"^{re.escape(ALWAYS_RUN_MARKER)}[^\S\n]*$", re.MULTILINE)

# Paths whose change the full suite answers for, as exact names or prefixes.
FULL_RUN_NAMES = frozenset({
    "Makefile",
    ".coveragerc",
    "pyproject.toml",
    "requirements-dev.txt",
    "requirements-security.txt",
    "bin/sd_install.py",
    # Shared code and what decides the gate's scope (sd:11313).
    "lib/sd_pack/sd_lib.py",
    "bin/sd-check",
    "lib/sd_pack/sd_check_scope.py",
    # The library's build and package files; `lib/sd_pack/` is the helper
    # modules, which select by name like `bin/` (sd:11310).
    "lib/_build.py",
    "lib/pyproject.toml",
})
FULL_RUN_PREFIXES = (".github/", "lib/sd_db/")

#: The module a documentation path selects, besides any that name it: the
#: citation sweep reads every page, so it runs for a docs change and is not
#: in the always-run set (sd:11313). The nightly full run covers a code change
#: that moves a cited line.
DOCS_MODULE = "tests.test_doc_citations"

# Source trees whose Python modules import one another.
IMPORTING_TREES = ("bin", "dashboard", "lib/sd_pack")

#: The folders an absolute import is looked up in: the ones a script or a
#: test runs with on its path (`bin/` and `lib/sd_pack/` beside the scripts,
#: `PYTHONPATH`'s `lib`, `dashboard` and `dashboard/tests`), plus the
#: importer's own folder.
IMPORT_ROOTS = ("bin", "lib/sd_pack", "dashboard", "dashboard/tests", "lib")


def token_pattern(name: str) -> re.Pattern[str]:
    """`name` as a whole token: no word character or hyphen on either side."""

    return re.compile(r"(?<![\w-])" + re.escape(name) + r"(?![\w-])")


def relative(root: pathlib.Path, raw: str) -> str | None:
    """`raw` as a forward-slash path inside `root`, or None when it is not one."""

    path = pathlib.Path(raw)
    if not path.is_absolute():
        path = root / path
    try:
        rel = path.resolve().relative_to(root.resolve())
    except ValueError:
        return None
    text = rel.as_posix()
    return None if text in ("", ".") else text


def names_for(rel: str) -> set[str]:
    """What a test would write to mean this path: the path, its name, its stem."""

    path = pathlib.PurePosixPath(rel)
    names = {rel, path.name}
    if path.suffix == ".py":
        names.add(path.stem)
    return names


def always_run(modules: dict[str, str]) -> frozenset[str]:
    """The modules declaring themselves whole-tree, read off their source."""

    return frozenset(name for name, text in modules.items()
                     if ALWAYS_RUN_PATTERN.search(text))


#: Folders whose `test_*.py` files are modules this script selects from:
#: the pack's own, the library's and the dashboard's, the last two moved
#: here from system (sd:5987). The runner shards all three (sd:8553).
TEST_DIRS = ("tests", "tests/sd_db", "dashboard/tests")


def module_name(rel: str) -> str:
    """The unittest name of the module at forward-slash path `rel`."""

    return rel.removesuffix(".py").replace("/", ".")


def test_modules(root: pathlib.Path) -> dict[str, str]:
    """Every `test_*.py` module name in `TEST_DIRS`, with its source."""

    return {
        module_name(path.relative_to(root).as_posix()):
            path.read_text(encoding="utf-8", errors="replace")
        for folder in TEST_DIRS
        for path in sorted((root / folder).glob("test_*.py"))
    }


class Unreadable(Exception):
    """A source the import closure cannot read, so the full suite runs."""


def is_python(path: pathlib.Path, text: str) -> bool:
    """A `.py` file, or a file with no suffix and no other interpreter's shebang."""

    if path.suffix == ".py":
        return True
    first = text.split("\n", 1)[0]
    return path.suffix == "" and not (first.startswith("#!") and "python" not in first)


def module_files(base: pathlib.PurePosixPath, dotted: str) -> set[str]:
    """The files importing `dotted` from `base` may run: each package's
    `__init__.py` on the way, and the module or package itself."""

    parts = [part for part in dotted.split(".") if part]
    files = {(base / "__init__.py").as_posix()} if not parts else set()
    for end in range(1, len(parts) + 1):
        stem = base.joinpath(*parts[:end])
        files |= {f"{stem.as_posix()}.py", (stem / "__init__.py").as_posix()}
    return files


def imported_files(path: str, text: str) -> set[str]:
    """Every forward-slash path an import anywhere in `text` may load.

    `ast` reads every form: `import a.b`, `import a as b`, a parenthesized
    or backslash-continued list, and an import inside a function or `try`.
    A relative import resolves against the importer's package; an absolute
    one against each of `IMPORT_ROOTS` and the importer's own folder. A
    `from m import n` counts `m.n` too, since `n` may be a submodule.
    """

    try:
        tree = ast.parse(text, filename=path)
    except (SyntaxError, ValueError) as error:
        raise Unreadable(f"{path} does not parse ({error.__class__.__name__}), "
                         "so its imports are unknown") from error
    here = pathlib.PurePosixPath(path).parent
    absolute = [here, *(pathlib.PurePosixPath(folder) for folder in IMPORT_ROOTS)]
    files: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                for base in absolute:
                    files |= module_files(base, alias.name)
        elif isinstance(node, ast.ImportFrom):
            bases = absolute
            if node.level:
                package = here
                for _ in range(node.level - 1):
                    package = package.parent
                bases = [package]
            module = node.module or ""
            for base in bases:
                files |= module_files(base, module)
                for alias in node.names:
                    files |= module_files(base, f"{module}.{alias.name}")
    return files


def imports_pattern(stem: str) -> re.Pattern[str]:
    """A line that reads like an import of `stem`.

    It answers for what `ast` cannot see: a script a module holds in a
    string and runs as a child (`tests/test_v2_queue.py` imports `sd_lane`
    that way), and a file that is not Python at all.

    `import x`, `from x import y`, `from .x import y` and `from . import a, x`.
    """

    name = re.escape(stem)
    return re.compile(
        rf"^\s*(?:import\s+{name}(?![\w-])"
        rf"|from\s+\.*{name}\s+import"
        rf"|from\s+\.+\s+import\s+[^\n]*(?<![\w-]){name}(?![\w-]))",
        re.MULTILINE)


def importers(root: pathlib.Path, rel: str) -> set[str]:
    """Paths of Python modules in `IMPORTING_TREES` importing `rel`, transitively."""

    loads: dict[str, tuple[set[str], str]] = {}
    others: dict[str, str] = {}
    for tree in IMPORTING_TREES:
        for file in sorted((root / tree).rglob("*")) if (root / tree).is_dir() else ():
            if file.is_file():
                name = file.relative_to(root).as_posix()
                text = file.read_text(encoding="utf-8", errors="replace")
                if is_python(file, text):
                    loads[name] = imported_files(name, text), text
                else:
                    others[name] = text
    found: set[str] = set()
    pending = [rel]
    while pending:
        target = pending.pop()
        source = pathlib.PurePosixPath(target)
        # A package's `__init__.py` is imported under its folder's name.
        stem = source.parent.name if source.stem == "__init__" else source.stem
        pattern = imports_pattern(stem)
        for path, text in others.items():
            if path != rel and pattern.search(text):
                raise Unreadable(f"{path} reads like an import of {stem} that is not Python "
                                 "the selector can parse")
        for path, (files, text) in loads.items():
            if path not in found and path != rel and (target in files or pattern.search(text)):
                found.add(path)
                pending.append(path)
    return found


def full_reason(root: pathlib.Path, rel: str | None, raw: str) -> str | None:
    """Why `rel` needs the full suite before any module is looked at, if it does."""

    if rel is None:
        return f"{raw} is not a path inside this checkout"
    if rel in FULL_RUN_NAMES or rel.startswith(FULL_RUN_PREFIXES):
        return f"{rel} is a path the full suite answers for"
    if (root / rel).is_dir():
        return f"{rel} is a directory"
    if any(re.fullmatch(rf"{re.escape(folder)}/test_[^/]*\.py", rel)
           for folder in TEST_DIRS):
        return None
    for folder in TEST_DIRS:
        if rel.startswith(f"{folder}/"):
            return f"{rel} is under {folder}/ and is not a test module"
    return None


def modules_for(root: pathlib.Path, rel: str, modules: dict[str, str]) -> set[str]:
    """The test modules naming `rel` or a module importing it; a test module is its own."""

    own = {module_name(rel)} & set(modules)
    if rel.endswith(".md"):
        own |= {DOCS_MODULE} & set(modules)
    names = names_for(rel)
    if rel.startswith(tuple(f"{tree}/" for tree in IMPORTING_TREES)):
        for importer in importers(root, rel):
            names |= names_for(importer)
    patterns = [token_pattern(name) for name in names]
    return own | {module for module, text in modules.items()
                  if any(pattern.search(text) for pattern in patterns)}


def test_importers(modules: dict[str, str], chosen: set[str]) -> set[str]:
    """`chosen` and every test module importing one of them, transitively.

    A test module can reach a command only through another test module:
    `tests/test_sd_review_oversize.py` takes `sd_review` from
    `tests.test_sd_review`, which loads `bin/sd-review` by path. A
    `test_*` name is distinct enough to match by its stem in any import.
    """

    found = set(chosen)
    pending = list(chosen)
    while pending:
        stem = re.escape(pending.pop().rsplit(".", 1)[-1])
        pattern = re.compile(
            rf"^\s*(?:from\s+[\w.]*(?<!\w){stem}\s+import"
            rf"|import\s+[\w.]*(?<!\w){stem}(?!\w)"
            rf"|from\s+[\w.]+\s+import\s+[^\n]*(?<!\w){stem}(?!\w))",
            re.MULTILINE)
        for module, text in modules.items():
            if module not in found and pattern.search(text):
                found.add(module)
                pending.append(module)
    return found


def select(root: pathlib.Path, changed: list[str]) -> tuple[list[str] | None, str]:
    """The modules to run and why, or None and why the full suite must run."""

    if not changed:
        return None, "no path was given, so there is nothing to narrow to"
    modules = test_modules(root)
    always = always_run(modules)
    if not always:
        return None, ("no test module declares itself whole-tree, so the "
                      "always-run set has drifted")
    chosen: set[str] = set()
    for raw in changed:
        rel = relative(root, raw)
        reason = full_reason(root, rel, raw)
        if reason:
            return None, reason
        assert rel is not None
        try:
            found = modules_for(root, rel, modules)
        except Unreadable as error:
            return None, str(error)
        if not found:
            return None, f"no test module names {rel}"
        chosen |= test_importers(modules, found) - always
    optional = len(modules) - len(always)
    if 2 * len(chosen) > optional:
        return None, f"the change selects {len(chosen)} of {optional} modules, so it is shared"
    return sorted(chosen | always), f"{len(changed)} changed path(s)"


def main(argv: list[str]) -> int:
    args = argv[1:]
    root = pathlib.Path(__file__).resolve().parents[2]
    if args[:1] == ["--root"] and len(args) >= 2:
        root, args = pathlib.Path(args[1]), args[2:]
    if args[:1] == ["--"]:
        args = args[1:]
    selection, reason = select(root, args)
    print(f"select-tests: {reason}", file=sys.stderr)
    print("\n".join(selection) if selection is not None else FULL)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
