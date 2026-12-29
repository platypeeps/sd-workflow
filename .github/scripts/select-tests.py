#!/usr/bin/env python3
"""Pick the test modules a set of changed files needs, or say the suite does.

`make check CHANGED="<paths>"` hands its paths to `run-tests.py`, which asks
this script what to run. It prints either the one line `full`, meaning run
every module, or the module names to run, one per line. Without `CHANGED` the
script is never asked and the full suite runs, which is sd:10 criterion 16:
the fast path is an argument, and the full suite stays the default.

Every doubt resolves to running more, never less:

* A path the full suite must answer for selects `full`: the `Makefile`,
  anything under `.github/`, the library's core modules (`CORE_LIBRARY`),
  a library module one of them imports, a library file that is not
  Python, `lib/_build.py`,
  `lib/pyproject.toml`, `lib/sd_pack/sd_lib.py`, what decides the
  gate's scope (`bin/sd-check`, `lib/sd_pack/sd_check_scope.py`), the Python and
  dependency configuration, every file of the
  installer (`INSTALLER`; its coverage gate needs the whole suite), and anything under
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
  5 s belongs here, since the lane gate meets it anyway. The repository-shape
  modules (vocabulary, code health with its file ceilings, skill shape, the
  hub-only marks, suite shape, help text) are here whatever they cost: 16 of
  20 lane gate failures in a week included one (sd:15149). The root walk
  left when the lane gate took this path (sd:11313): a narrowed gate skips
  it, and the nightly full run is what answers for it. A `.md` path selects the citation sweep. The set is not
  written here. A module that
  walks the tree declares it, with `ALWAYS_RUN_MARKER` on a line of its own,
  and this script greps for that -- so a whole-tree module joins the set by
  existing rather than by being remembered. It was a hand-typed tuple of nine
  names until sd:1389, and a whole-tree grep of cut symbols was not one of
  them. If no module carries the marker the set has drifted and the
  answer is `full`.

A test module is selected when its source names the changed path, its file
name, or its module stem, as a whole token; `bin/sd` by its path alone, and
a package's `__init__.py` or `__main__.py` by the package's name, since
`sd` and `__main__` are words in nearly every test. A change under `bin/`,
`dashboard/`, `plugins/`, `lib/sd_pack/` or `lib/sd_db/` also selects the tests that
name any file there that imports it, followed to a fixed point. Inside the
library a function-level import is a cycle breaker: its module is an
importer, but the walk goes no further through it; and the package
`__init__.py` is no importer, while the names it re-exports count as
names of the module they come from (pack sd:13588). The closure parses
each Python source with `ast` and resolves each import to the files it
may load, so every form counts: `import a.b`, `import a as b`, a parenthesized or
backslash-continued list, and an import inside a function or a `try`
(sd:11313 review: a regex read only the first line of `from . import
(...)`). `importlib.import_module` and `__import__` on a string count as
imports; one ending in a value counts every module under its literal part,
but only to join a selection a named import or a test's name made: it
names no one module, so a file only it reaches selects the full suite.
A line in a string that reads like an import of the changed stem counts
too: it is how a module holding a child script reaches its imports, which
`ast` cannot see. Comments and aliases in code name nothing. A Python
source there that does not parse selects `full`, and so does any other
file that reads like an import of the changed stem: the closure cannot
follow what it cannot read.

No import reaches a hyphenated `bin/` tool: `import sd-pr-state` is not
something Python can say, and such a tool is loaded by a `SourceFileLoader`
from a name held in a string. So a hyphenated tool is selected by the tests
that write its name. A change that reaches a `bin/` command also selects
the tests that run it without its name: one that lists `bin/` or every
tracked file and runs what it finds, and, for `bin/sd`, one that builds
its path from a bin folder and `"sd"` or calls a test helper that does
(lane review of build/sd-13588-speed). Such a test joins a selection and
never makes one: a new, deleted or unmapped command no test names still
selects the full suite. A test that reaches a file without
naming it -- a walk of a whole directory it only reads, a command a source
runs as a child, a name the package re-exports used by a source rather than a test,
an `import_module` whose name holds no literal -- is not selected unless it
is in the always-run set. That is the price of a fast path, and it is why
the nightly full run exists (sd:11313), and why CI never runs this.
"""

from __future__ import annotations

import ast
import fnmatch
import os
import pathlib
import re
import subprocess
import sys
import unicodedata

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
    # The dispatcher itself: tests run it through many path spellings
    # (BIN / "sd", Path(_BIN) / "sd"), so only indirect matches narrow
    # (lane review of build/sd-13588-speed).
    "bin/sd",
    # Shared code and what decides the gate's scope (sd:11313).
    "lib/sd_pack/sd_lib.py",
    "bin/sd-check",
    "lib/sd_pack/sd_check_scope.py",
    # The library's build and package files; `lib/sd_pack/` is the helper
    # modules, which select by name like `bin/` (sd:11310).
    "lib/_build.py",
    "lib/pyproject.toml",
})
FULL_RUN_PREFIXES = (".github/",)
#: The installer's files, in the spelling of its coverage gate (`PATHSPEC` in
#: `check-installer-coverage.py`): only a full run reaches that gate, so a file
#: split out of the installer answers the full suite as the installer does.
INSTALLER = "bin/sd_install*.py"

#: The library, `sd_db`. Its modules select by import closure like `bin/`
#: (pack sd:13588); what is not Python there -- a migration, `py.typed` --
#: selects the full suite, since no import names it.
LIBRARY = "lib/sd_db/"

#: The library's core: the store's connection, schema, reads, writes, paths
#: and hub client, and the package every `import sd_db` runs. A change to
#: one selects the full suite (operator ruling, pack sd:13588).
CORE_LIBRARY = frozenset(f"{LIBRARY}{name}.py" for name in (
    "__init__", "database", "schema", "reads", "writes", "paths", "remote"))

#: The package every `import sd_db` runs first.
PACKAGE = f"{LIBRARY}__init__.py"

#: The module a documentation path selects, besides any that name it: the
#: citation sweep reads every page, so it runs for a docs change and is not
#: in the always-run set (sd:11313). The nightly full run covers a code change
#: that moves a cited line.
DOCS_MODULE = "tests.test_doc_citations"

# Source trees whose Python modules import one another.
IMPORTING_TREES = ("bin", "dashboard", "lib/sd_pack", "lib/sd_db", "plugins")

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


#: Paths a test names only by their path, written either way. `bin/sd` is
#: the dispatcher every verb runs through, and `sd` is a word in nearly
#: every test module (`sd.db`, `.local/share/sd`, `sd:123`): as a name it
#: selected 409 of 428 modules, so every change reaching a verb ran the
#: full suite (pack sd:13588).
PATH_ONLY = frozenset({"bin/sd"})

#: A package's own files, which a test names by the package.
PACKAGE_FILES = frozenset({"__init__.py", "__main__.py"})


def names_for(rel: str) -> set[str]:
    """What a test would write to mean this path: the path, its name, its stem."""

    path = pathlib.PurePosixPath(rel)
    if rel in PATH_ONLY:
        # Either quote: tests build the path as ROOT / "bin" / "sd" and as ROOT / 'bin' / 'sd'.
        return {rel, *(" / ".join(f"{q}{part}{q}" for part in path.parts) for q in "\"'")}
    if path.name in PACKAGE_FILES:
        # `__main__` is in every test's `if __name__ == "__main__"`, and
        # `__init__` in many: as names they selected 325 and 88 of 428
        # modules (pack sd:13588). A test means a package by its own name.
        folder = path.parent.as_posix()
        roots = [root for root in IMPORT_ROOTS if folder.startswith(f"{root}/")]
        dotted = folder.removeprefix(f"{max(roots, key=len)}/") if roots else folder
        return {rel, path.parent.name, dotted.replace("/", ".")}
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


class FullRun(Exception):
    """What the import closure found that the full suite must answer for."""


class Unreadable(FullRun):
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


#: The calls that import a module named in a string: `importlib.import_module`
#: and `__import__`, however the function is reached (pack sd:13588).
DYNAMIC_IMPORTS = frozenset({"import_module", "__import__"})

#: What `imported_files` writes after a path prefix to mean every file under
#: it: `import_module(f"sd_db.{name}")` may load any module of `sd_db`.
ANY = "*"


def dynamic_name(node: ast.Call) -> tuple[str, bool] | None:
    """The dotted name a call to `import_module` or `__import__` loads, and
    whether its end is unknown, or None when the call names nothing readable.

    A string literal is the whole name. An f-string is read up to its first
    value; one that starts with `{__package__}` is relative to the caller's
    package. `import_module(name)` with no literal part reads as nothing: the
    module docstring names that limit.
    """

    function = node.func
    called = (function.attr if isinstance(function, ast.Attribute)
              else function.id if isinstance(function, ast.Name) else None)
    if called not in DYNAMIC_IMPORTS or not node.args:
        return None
    argument = node.args[0]
    if isinstance(argument, ast.Constant):
        return (argument.value, False) if isinstance(argument.value, str) else None
    if not isinstance(argument, ast.JoinedStr):
        return None
    text, relative = "", False
    for index, part in enumerate(argument.values):
        if isinstance(part, ast.Constant) and isinstance(part.value, str):
            text += part.value
        elif (index == 0 and isinstance(part, ast.FormattedValue)
              and isinstance(part.value, ast.Name) and part.value.id == "__package__"):
            relative = True  # the caller's package: what follows starts with "."
        else:
            return (text, True) if relative or text.strip(".") else None
    return text, False


#: The nodes whose body runs only when called: an import there is lazy.
SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


def imports_by_kind(path: str, text: str) -> tuple[set[str], set[str]]:
    """The paths an import in `text` may load: at module level, and in a
    function, which runs only when the function is called.

    `ast` reads every form: `import a.b`, `import a as b`, a parenthesized
    or backslash-continued list, and an import inside a function or `try`.
    A relative import resolves against the importer's package; an absolute
    one against each of `IMPORT_ROOTS` and the importer's own folder. A
    `from m import n` counts `m.n` too, since `n` may be a submodule.
    `import_module("m")` and `__import__("m")` count as `import m`; one whose
    name ends in a value counts every file under the literal part, written
    as that path prefix followed by `ANY`.
    """

    try:
        tree = ast.parse(text, filename=path)
    except (SyntaxError, ValueError) as error:
        raise Unreadable(f"{path} does not parse ({error.__class__.__name__}), "
                         "so its imports are unknown") from error
    here = pathlib.PurePosixPath(path).parent
    absolute = [here, *(pathlib.PurePosixPath(folder) for folder in IMPORT_ROOTS)]

    def package(level: int) -> pathlib.PurePosixPath:
        found = here
        for _ in range(level - 1):
            found = found.parent
        return found

    eager: set[str] = set()
    lazy: set[str] = set()
    pending: list[tuple[ast.AST, bool]] = [(tree, False)]
    while pending:
        node, in_function = pending.pop()
        files = lazy if in_function else eager
        if isinstance(node, ast.Import):
            for alias in node.names:
                for base in absolute:
                    files |= module_files(base, alias.name)
        elif isinstance(node, ast.ImportFrom):
            bases = [package(node.level)] if node.level else absolute
            module = node.module or ""
            for base in bases:
                files |= module_files(base, module)
                for alias in node.names:
                    files |= module_files(base, f"{module}.{alias.name}")
        elif isinstance(node, ast.Call) and (named := dynamic_name(node)) is not None:
            name, open_end = named
            level = len(name) - len(name.lstrip("."))
            dotted = name[level:]
            known, _, tail = dotted.rpartition(".") if open_end else (dotted, "", "")
            for base in [package(level)] if level else absolute:
                files |= module_files(base, known)
                if open_end:
                    prefix = base.joinpath(*known.split(".")) if known else base
                    files.add(f"{prefix.as_posix()}/{tail}{ANY}")
        inner = in_function or isinstance(node, SCOPES)
        pending.extend((child, inner) for child in ast.iter_child_nodes(node))
    return eager, lazy


def held_strings(path: str, text: str) -> str:
    """The text of every string in Python source `text`, one per line.

    The import-like lines of a child script live there: the only imports
    `ast` cannot read in a source it parses.
    """

    tree = ast.parse(text, filename=path)
    return "\n".join(node.value for node in ast.walk(tree)
                     if isinstance(node, ast.Constant) and isinstance(node.value, str))


def imported_files(path: str, text: str) -> set[str]:
    """Every forward-slash path an import anywhere in `text` may load."""

    eager, lazy = imports_by_kind(path, text)
    return eager | lazy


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


#: A name `imports_pattern` can only match as a whole run of these, so a set
#: of the runs each import-like line names answers for it without a search.
SIMPLE_NAME = re.compile(r"[\w-]+")

#: The import-like lines of `imports_pattern`, each capturing what it names:
#: the first module of `import x`, the module of `from .x import`, and the
#: list of `from . import a, x`, read for its runs.
IMPORT_LINES = (
    re.compile(r"^\s*import\s+([\w-]+)", re.MULTILINE),
    re.compile(r"^\s*from\s+\.*([\w-]+)\s+import", re.MULTILINE),
    re.compile(r"^\s*from\s+\.+\s+import\s+([^\n]*)", re.MULTILINE),
)


def import_line_names(text: str) -> frozenset[str]:
    """Each simple name `imports_pattern` finds an import of in `text`."""

    return frozenset(name for pattern in IMPORT_LINES for found in pattern.findall(text)
                     for name in SIMPLE_NAME.findall(found))


def composed(path: str) -> str:
    """`path` in the one Unicode form both listings are compared in.

    git on a Mac prints composed names; HFS+ lists decomposed ones, and
    APFS lists a name as it was written.
    """

    return unicodedata.normalize("NFC", path)


def ignored_paths(root: pathlib.Path) -> frozenset[str]:
    """The untracked paths git ignores in `IMPORTING_TREES`, `composed`, a whole folder as one.

    A tool's cache is no source: mypy's ignores itself with a `.gitignore`
    that has no suffix, so it read as Python that does not parse, and every
    selection in that worktree was the full suite (sd:13982). Where git
    gives no answer, nothing is left out, which only runs more.
    """

    try:
        listed = subprocess.run(
            ["git", "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z",
             "--", *IMPORTING_TREES], cwd=root, capture_output=True, check=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError) as error:
        print(f"select-tests: git named no ignored file ({error.__class__.__name__}), "
              "so each one is read as a source", file=sys.stderr)
        return frozenset()
    return frozenset(composed(os.fsdecode(name)).rstrip("/") for name in listed.split(b"\0") if name)


class Sources:
    """The sources in `IMPORTING_TREES`, read and parsed once per selection.

    The closure walks hundreds of targets once `lib/sd_db/` is a tree
    (pack sd:13588); a search of every source per target took minutes.
    A source that does not parse is kept as the reason, and raised only
    when a closure is asked for, as before.

    Two library edges stop the walk (pack sd:13588). A function-level
    import inside `lib/sd_db/` breaks an import cycle (`from . import hub
    # hub imports this module`): the module holding it is an importer, but
    its own importers are not followed through it, or every library module
    reached every other one and each change ran the full suite. And the
    package `__init__.py` is no importer: what it re-exports joins the
    names a test may write for the module it took them from.
    """

    def __init__(self, root: pathlib.Path) -> None:
        self.texts: dict[str, str] = {}
        self.python: set[str] = set()
        self.loaders: dict[str, set[str]] = {}
        self.cycle_breakers: dict[str, set[str]] = {}
        self.prefixes: list[tuple[str, str, bool]] = []
        self.named: dict[str, set[str]] = {}
        self.reexports: dict[str, set[str]] = {}
        self.unreadable: Unreadable | None = None
        ignored = ignored_paths(root)
        for tree in IMPORTING_TREES:
            for file in sorted((root / tree).rglob("*")) if (root / tree).is_dir() else ():
                path = file.relative_to(root).as_posix()
                inside = pathlib.PurePosixPath(composed(path))
                if not ignored.isdisjoint(map(str, (inside, *inside.parents))):
                    continue
                if not file.is_file():
                    continue
                text = file.read_text(encoding="utf-8", errors="replace")
                python = is_python(file, text)
                lines = text
                eager: set[str] = set()
                lazy: set[str] = set()
                if python:
                    self.python.add(path)
                    try:
                        eager, lazy = imports_by_kind(path, text)
                    except Unreadable as error:
                        self.unreadable = self.unreadable or error
                        continue
                    # In Python `ast` reads the code; only a string can hold
                    # an import it cannot see, so a comment or an alias such
                    # as `from . import build as builds` names nothing.
                    lines = held_strings(path, text)
                self.texts[path] = lines
                for name in import_line_names(lines):
                    self.named.setdefault(name, set()).add(path)
                if not python:
                    continue
                if path == PACKAGE:
                    self.read_reexports(text)
                    continue
                library = path.startswith(LIBRARY)
                for loaded in eager | lazy:
                    stops = library and loaded not in eager
                    if loaded.endswith(ANY):
                        self.prefixes.append((loaded.removesuffix(ANY), path, stops))
                    else:
                        edges = self.cycle_breakers if stops else self.loaders
                        edges.setdefault(loaded, set()).add(path)

    def read_reexports(self, text: str) -> None:
        """The names the package takes from each module: `from .x import a as b` gives x `b`."""

        here = pathlib.PurePosixPath(PACKAGE).parent
        for node in ast.walk(ast.parse(text, filename=PACKAGE)):
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                names = {alias.asname or alias.name for alias in node.names}
                for loaded in module_files(here, node.module or ""):
                    self.reexports.setdefault(loaded, set()).update(names)

    def naming(self, stem: str) -> set[str]:
        """The sources with a line that reads like an import of `stem`."""

        if SIMPLE_NAME.fullmatch(stem):
            return self.named.get(stem, set())
        pattern = imports_pattern(stem)
        return {path for path, text in self.texts.items() if pattern.search(text)}

    def importers(self, rel: str, wildcards: bool = True) -> set[str]:
        """Paths of Python modules in `IMPORTING_TREES` importing `rel`, transitively.

        With `wildcards` false, an import whose name ends in a value
        (`import_module(f"sd_db.{name}")`) is no edge: it reaches every
        file under its literal part, so it names none of them.
        """

        if self.unreadable is not None:
            raise self.unreadable
        found: set[str] = set()
        followed = {rel}
        pending = [rel]
        while pending:
            target = pending.pop()
            source = pathlib.PurePosixPath(target)
            # A package's `__init__.py` is imported under its folder's name.
            stem = source.parent.name if source.stem == "__init__" else source.stem
            by_line = self.naming(stem)
            for path in sorted(by_line - self.python - {rel}):
                raise Unreadable(f"{path} reads like an import of {stem} that is not Python "
                                 "the selector can parse")
            # An import loads a module, never a data file such as Help's `help.md` (sd:13612).
            loadable = source.suffix in ("", ".py")
            matching = [(path, stops) for prefix, path, stops in self.prefixes
                        if wildcards and loadable and target.startswith(prefix)]
            stop = (self.cycle_breakers.get(target, set())
                    | {path for path, stops in matching if stops})
            # A line in Python that `ast` read as a cycle breaker stays one;
            # one it did not read is a script held in a string, and follows.
            follow = (self.loaders.get(target, set())
                      | {path for path, stops in matching if not stops}
                      | (by_line & self.python - {PACKAGE} - stop))
            found |= (follow | stop) - {rel}
            for path in sorted(follow - followed):
                followed.add(path)
                pending.append(path)
        return found

    def names(self, rel: str) -> set[str]:
        """What a test may write to mean `rel`: `names_for`, and what the package re-exports from it."""

        return names_for(rel) | self.reexports.get(rel, set())


def full_reason(root: pathlib.Path, rel: str | None, raw: str) -> str | None:
    """Why `rel` needs the full suite before any module is looked at, if it does."""

    if rel is None:
        return f"{raw} is not a path inside this checkout"
    if rel in FULL_RUN_NAMES or rel.startswith(FULL_RUN_PREFIXES) or fnmatch.fnmatchcase(rel, INSTALLER):
        return f"{rel} is a path the full suite answers for"
    if rel in CORE_LIBRARY:
        return f"{rel} is a core library module, so the full suite answers for it"
    if rel.startswith(LIBRARY) and not rel.endswith(".py"):
        return f"{rel} is library data no import names, so the full suite answers for it"
    if (root / rel).is_dir():
        return f"{rel} is a directory"
    if any(re.fullmatch(rf"{re.escape(folder)}/test_[^/]*\.py", rel)
           for folder in TEST_DIRS):
        return None
    for folder in TEST_DIRS:
        if rel.startswith(f"{folder}/"):
            return f"{rel} is under {folder}/ and is not a test module"
    return None


#: A run `token_pattern` treats as one token: a simple name matches as a
#: whole token exactly when it is one of these runs.
TOKEN_RUN = re.compile(r"[\w-]+")


#: The dispatcher, which tests run by many spellings that hold no path.
DISPATCHER = "bin/sd"

#: `sd` as a whole string, the last part of a path a test builds to run the
#: dispatcher: `BIN / "sd"`, `Path(review._BIN) / 'sd'`, `("sd-ship", "sd")`.
SD_STRING = re.compile(r"""(['"])sd\1""")

#: A bin folder: `BIN`, `_BIN`, `bin_dir`, `"bin"`, `ROOT / "bin"`. Not `binary`.
BIN_WORD = re.compile(r"(?<![A-Za-z0-9])bin(?![A-Za-z0-9])", re.IGNORECASE)

#: A listing of a bin folder on one line (`BIN.iterdir()`, `(ROOT /
#: "bin").glob("*")`), or of every tracked file, which a test may run: one
#: that lists and runs runs every command it finds (`tests/test_lane_chdir.py`,
#: `tests/test_entrypoint_imports.py`).
BIN_LISTING = re.compile(
    r"^[^\n]*(?:(?<![A-Za-z0-9])bin(?![A-Za-z0-9])[^\n]*\b(?:iterdir|r?glob|listdir|scandir)\("
    r"|\b(?:iterdir|r?glob|listdir|scandir)\([^\n]*(?<![A-Za-z0-9])bin(?![A-Za-z0-9]))",
    re.MULTILINE | re.IGNORECASE)
TRACKED_LISTING = re.compile(r"\bls-files\b")
#: A way to run a listed file: a child process, or a load by path.
EXECUTION = re.compile(r"\bsubprocess\b|\bos\.exec")
LOAD_BY_PATH = re.compile(r"\bSourceFileLoader\b|\brunpy\b|\bspec_from_file_location\b")


def runs_listed_commands(text: str) -> bool:
    """Whether a test lists `bin/`, or every tracked file, and runs or loads what it lists."""

    loads = bool(LOAD_BY_PATH.search(text))
    return bool((BIN_LISTING.search(text) and (loads or EXECUTION.search(text)))
                or (TRACKED_LISTING.search(text) and loads))


def is_script(rel: str) -> bool:
    """A command in `bin/`: a file there with no `.py` suffix."""

    return rel.startswith("bin/") and "/" not in rel[4:] and not rel.endswith(".py")


def runs_dispatcher(text: str) -> bool:
    """Whether `text` builds a path to `bin/sd` from a bin folder and `"sd"`."""

    return bool(SD_STRING.search(text) and BIN_WORD.search(text))


def helper_runners(root: pathlib.Path) -> frozenset[str]:
    """The names a test helper defines that run the dispatcher, transitively.

    `tests/sd_db/support.py` holds `SD = PACK / "bin" / "sd"` and
    `sd_db_argv`, which uses it: a test calling either runs `bin/sd`
    without naming it. A helper that does not parse lends no names; the
    tests that import it are test modules the selector reads anyway.
    """

    found: set[str] = set()
    for folder in TEST_DIRS:
        for path in sorted((root / folder).glob("*.py")):
            if path.name.startswith("test_"):
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if not runs_dispatcher(text):
                continue
            try:
                tree = ast.parse(text, filename=str(path))
            except (SyntaxError, ValueError):
                continue
            defined: dict[str, str] = {}
            for node in tree.body:
                segment = ast.get_source_segment(text, node) or ""
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    defined[node.name] = segment
                elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    for target in targets:
                        if isinstance(target, ast.Name):
                            defined[target.id] = segment
            runners = {name for name, segment in defined.items() if runs_dispatcher(segment)}
            while True:
                more = {name for name, segment in defined.items() if name not in runners
                        and not runners.isdisjoint(TOKEN_RUN.findall(segment))}
                if not more:
                    break
                runners |= more
            found |= runners
    return frozenset(found)


def script_runners(root: pathlib.Path, scripts: set[str], modules: dict[str, str],
                   tokens: dict[str, frozenset[str]]) -> set[str]:
    """The test modules running one of `scripts` without writing its name.

    A test that lists `bin/` and runs what it finds runs every command; one
    that builds `bin/sd` from a bin folder and `"sd"`, or calls a helper
    that does, runs the dispatcher (lane review of build/sd-13588-speed).
    A hyphenated command a test runs by name is matched by that name.
    """

    if not scripts:
        return set()
    found = {module for module, text in modules.items() if runs_listed_commands(text)}
    if DISPATCHER in scripts:
        helpers = helper_runners(root)
        found |= {module for module, text in modules.items()
                  if runs_dispatcher(text) or not helpers.isdisjoint(tokens[module])}
    return found


def modules_for(root: pathlib.Path, rel: str, modules: dict[str, str],
                sources: Sources | None = None,
                tokens: dict[str, frozenset[str]] | None = None) -> set[str]:
    """The test modules naming `rel` or a module importing it; a test module is its own.

    `sources` and `tokens` are what `select` reads once for every path.
    """

    own = {module_name(rel)} & set(modules)
    if rel.endswith(".md"):
        own |= {DOCS_MODULE} & set(modules)
    names = names_for(rel)
    if tokens is None:
        tokens = {module: frozenset(TOKEN_RUN.findall(text)) for module, text in modules.items()}
    reached = {rel}
    if rel.startswith(tuple(f"{tree}/" for tree in IMPORTING_TREES)):
        sources = sources or Sources(root)
        found = sources.importers(rel)
        for core in sorted(found & CORE_LIBRARY):
            raise FullRun(f"{core} imports {rel}, so the full suite answers for it")
        named = sources.importers(rel, wildcards=False)
        names = sources.names(rel)
        for importer in named:
            names |= sources.names(importer)
        reached |= found
    specific = own | naming(names, modules, tokens)
    # A runner, and a source an open-ended import reaches, join a selection
    # and never make one: a new, deleted or unmapped file only they reach
    # keeps the full-suite fallback (lane review rounds 4 and 5 of
    # build/sd-13588-speed).
    if not specific:
        return specific
    joined: set[str] = set()
    for importer in reached - {rel}:
        joined |= sources.names(importer) if sources else set()
    return (specific | naming(joined, modules, tokens)
            | script_runners(root, set(filter(is_script, reached)), modules, tokens))


def naming(names: set[str], modules: dict[str, str], tokens: dict[str, frozenset[str]]) -> set[str]:
    """The test modules writing one of `names` as a whole token."""

    if not names:
        return set()
    simple = {name for name in names if TOKEN_RUN.fullmatch(name)}
    rest = sorted(names - simple, key=len, reverse=True)
    pattern = (re.compile(r"(?<![\w-])(?:" + "|".join(map(re.escape, rest)) + r")(?![\w-])")
               if rest else None)
    return {module for module, text in modules.items()
            if not simple.isdisjoint(tokens[module])
            or (pattern is not None and pattern.search(text))}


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


#: The dashboard's area (pack sd:15860): its package and the test modules beside it. In a change inside it
#: alone, a path the closure cannot narrow runs the area (`area_modules`), not the full suite: the closure
#: follows each command that loads the dashboard by name and takes every importer's bare stem (`notes`,
#: `server`, `today`) for a name a test writes, so each of the package's 104 Python files selected 389 of
#: 406 modules, and a style sheet no test names selected nothing. A path the closure narrows keeps its
#: answer, and so does everything `full_reason` or a core importer sends to the full suite. What the area
#: leaves out is a test outside the dashboard that reaches it with none of the area's names: neither the
#: package, a changed path, a command that loads the dashboard, that command's verb as a quoted word, nor
#: a test module of those. The nightly full run answers.
AREA_PATHS = ("dashboard/sd_dashboard/", "dashboard/tests/", "plugins/")
#: The area's test modules, by the prefix of their names, and its package as a test writes it.
AREA_TESTS = "dashboard.tests."
AREA_PACKAGE = "sd_dashboard"
#: The trees a source outside the area loads it from, and how a line that does so reads: `sd_operations`
#: calls `importlib.import_module("sd_dashboard.health_collectors")`.
AREA_CALLERS = ("bin", "lib/sd_pack", "lib/sd_db")
AREA_IMPORT = re.compile(
    rf"""(?:^[^\S\n]*(?:from|import)[^\S\n]+|(?:import_module|__import__)\(\s*["']){AREA_PACKAGE}\b""",
    re.MULTILINE)
#: The verbs each caller loads the dashboard under, by the caller's stem. A test runs one through the
#: dispatcher and names no module: `sd today` reads `sd_dashboard.now_screen`, and no test names
#: `sd_today`. A test module that writes one as a quoted word runs with the area; `"builds"` is a word
#: too, and matching too much is the safe side. A caller that is no verb's module has none, and one
#: missing here is the full suite. No source gives these: `sd_main` registers `shadow` and `plugin`.
AREA_VERBS: dict[str, tuple[str, ...]] = {
    "sd_today": ("today",), "sd_shadow": ("shadow",), "sd_operations": ("builds", "services"),
    "sd_controls": ("reports",), "sd_main_plugin": ("plugin",), "sd_plugin_new": ("plugin",),
    "sd_lane_land": ()}


def area_callers(root: pathlib.Path) -> set[str]:
    """The Python sources in `AREA_CALLERS` with a line importing the area's package or a module of it.

    Every one of them answers for any path of the area: a caller of one module reaches the others
    through the package's own imports, as `sd_today` loads `now_screen`, which imports `today_reports`.
    """

    found: set[str] = set()
    for tree in AREA_CALLERS:
        for file in sorted((root / tree).rglob("*")) if (root / tree).is_dir() else ():
            if not file.is_file():
                continue
            text = file.read_text(encoding="utf-8", errors="replace")
            if is_python(file, text) and AREA_IMPORT.search(text):
                found.add(file.relative_to(root).as_posix())
    return found


def area_modules(root: pathlib.Path, paths: list[str], modules: dict[str, str],
                 tokens: dict[str, frozenset[str]]) -> set[str]:
    """What `paths`, all inside the area, run besides the always-run set where the closure does not narrow.

    Every test module of the area, the modules naming the package, a
    changed path or its file name, or a source outside that imports the
    dashboard (`area_callers`), the ones writing a verb of such a source
    as a quoted word (`AREA_VERBS`), and every test module importing one of those
    (`test_importers`), as for any other path. A changed file's bare stem names nothing here: `notes` and
    `server` are words in a hundred test modules, and a test outside the
    dashboard writes a module of it after the package's name. A `.md` adds
    the citation sweep, as it does everywhere.
    """

    names = {AREA_PACKAGE}
    for rel in paths:
        names.add(rel)
        if pathlib.PurePosixPath(rel).name not in PACKAGE_FILES:
            names.add(pathlib.PurePosixPath(rel).name)
    verbs: set[str] = set()
    for caller in area_callers(root):
        names |= names_for(caller)
        stem = pathlib.PurePosixPath(caller).stem
        if stem not in AREA_VERBS:
            raise FullRun(f"{caller} loads the dashboard, and AREA_VERBS names no verb for it")
        verbs.update(AREA_VERBS[stem])
    chosen = {module for module in modules if module.startswith(AREA_TESTS)} | naming(names, modules, tokens)
    if verbs:
        quoted = re.compile("[\"'](?:" + "|".join(map(re.escape, sorted(verbs))) + ")[\"']")
        chosen |= {module for module, text in modules.items() if quoted.search(text)}
    if any(rel.endswith(".md") for rel in paths):
        chosen |= {DOCS_MODULE} & set(modules)
    return test_importers(modules, chosen)


def select(root: pathlib.Path, changed: list[str]) -> tuple[list[str] | None, str]:
    """The modules to run and why, or None and why the full suite must run."""

    if not changed:
        return None, "no path was given, so there is nothing to narrow to"
    modules = test_modules(root)
    always = always_run(modules)
    if not always:
        return None, ("no test module declares itself whole-tree, so the "
                      "always-run set has drifted")
    paths: list[str] = []
    for raw in changed:
        rel = relative(root, raw)
        reason = full_reason(root, rel, raw)
        if reason:
            return None, reason
        assert rel is not None
        if rel not in paths:  # sd:14221: `a` and `./a` are one change; one traversal
            paths.append(rel)
    tokens = {module: frozenset(TOKEN_RUN.findall(text)) for module, text in modules.items()}
    optional = len(modules) - len(always)
    in_area = all(rel.startswith(AREA_PATHS) for rel in paths)
    # Read once for every path: a closure per path re-read the whole tree.
    sources = (Sources(root) if any(rel.startswith(tuple(f"{tree}/" for tree in IMPORTING_TREES))
                                    for rel in paths) else None)
    chosen: set[str] = set()
    wide: list[str] = []  # the area's paths the closure cannot narrow
    for rel in paths:
        try:
            found = modules_for(root, rel, modules, sources, tokens)
        except FullRun as error:
            return None, str(error)
        picked = found - always
        if not (in_area and 2 * len(picked) > optional):  # past half already: its importers change nothing
            picked = test_importers(modules, found) - always
        if in_area and (not found or 2 * len(picked) > optional):
            wide.append(rel)
            picked = set()
        elif not found:
            return None, f"no test module names {rel}"
        chosen |= picked
        if 2 * len(chosen) > optional:
            return None, f"the change selects {len(chosen)} of {optional} modules, so it is shared"
    if wide:  # once for them all: the importers step reads every test module for each one it adds
        try:
            chosen |= area_modules(root, wide, modules, tokens) - always
        except FullRun as error:
            return None, str(error)
        if 2 * len(chosen) > optional:
            return None, f"the change selects {len(chosen)} of {optional} modules, so it is shared"
    return sorted(chosen | always), (f"{len(changed)} changed path(s)"
                                     + (f", the dashboard's area for {len(wide)}" if wide else ""))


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
