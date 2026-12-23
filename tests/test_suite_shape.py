"""Every test in `tests/` is reachable however the file is run.

`unittest discover` imports a module and collects from it afterwards, so a
`if __name__ == "__main__": unittest.main()` block sitting halfway down the
file is invisible to CI. Run that same file directly and `unittest.main()`
executes at the line it appears on -- before the classes below it exist -- and
those tests are silently skipped. Two files in this suite had drifted into
that shape, hiding 32 and 70 tests respectively from direct execution.

The check enumerates `tests/` and parses each module rather than naming the
files that were wrong when it was written; the next file to grow a class after
its runner block is the one a hand-kept list would miss.
"""

# A builder runs this shape check before its report, not the lane gate first (sd:15149).
# select-tests: always-run

from __future__ import annotations

import ast
import functools
import inspect
import os
import pathlib
import runpy
import subprocess
import tempfile
import unittest
import warnings

TESTS = pathlib.Path(__file__).resolve().parent
REPO_ROOT = TESTS.parent

#: Every directory whose `test_*.py` files the runner shards, as
#: `.github/scripts/run-tests.py` lists them: not `tests/` alone (sd:11442).
SUITE_DIRS = (TESTS, TESTS / "sd_db", REPO_ROOT / "dashboard" / "tests")


def runner_modules() -> list[pathlib.Path]:
    """The `test_*.py` modules in every suite directory, on disk."""

    return sorted(path for folder in SUITE_DIRS for path in folder.glob("test_*.py"))


def main_guard_line(tree: ast.Module) -> int | None:
    """The line of the module's `if __name__ == "__main__":`, if it has one.

    The operator and the comparand are both checked, not just the left-hand
    name. A predicate matching any top-level `if` that mentions `__name__`
    would also claim `if __name__ != "__main__"` and `if __name__ in NAMES`,
    which run in the opposite case or in no particular case -- and reporting a
    guard line for a block that is not a guard would fail modules that are
    shaped correctly.
    """

    for node in tree.body:
        if not isinstance(node, ast.If):
            continue
        test = node.test
        if not (isinstance(test, ast.Compare)
                and isinstance(test.left, ast.Name)
                and test.left.id == "__name__"
                and len(test.ops) == 1
                and isinstance(test.ops[0], ast.Eq)
                and len(test.comparators) == 1):
            continue
        right = test.comparators[0]
        if isinstance(right, ast.Constant) and right.value == "__main__":
            return node.lineno
    return None


class SuiteShapeTests(unittest.TestCase):
    def test_no_module_defines_anything_after_its_runner_block(self) -> None:
        offenders = []
        for path in runner_modules():
            tree = ast.parse(path.read_text(encoding="utf-8"))
            guard = main_guard_line(tree)
            if guard is None:
                continue
            after = [n.name for n in tree.body
                     if isinstance(n, (ast.ClassDef, ast.FunctionDef)) and n.lineno > guard]
            if after:
                offenders.append(f"{path.relative_to(REPO_ROOT)}: {', '.join(after)} defined after line {guard}")
        self.assertEqual(offenders, [], "\n".join(offenders))

    def test_the_predicate_recognises_a_guard_and_rejects_near_misses(self) -> None:
        """The control, as a fixture rather than as a count.

        `main_guard_line` returning `None` for every module would make the test
        above pass over an entire suite of offenders without comparing
        anything. Asserting that against the repository's own file count made
        the control brittle in the ordinary direction -- reorganising the suite
        would fail it while the invariant still held -- so the predicate is
        exercised directly instead. The near-misses are the ones the earlier,
        looser predicate wrongly claimed.
        """

        self.assertEqual(
            main_guard_line(ast.parse('if __name__ == "__main__":\n    main()\n')), 1)
        for near_miss in ('if __name__ != "__main__":\n    main()\n',
                          'if __name__ in NAMES:\n    main()\n',
                          'if __name__ == "__test__":\n    main()\n',
                          'def f():\n    if __name__ == "__main__":\n        main()\n'):
            self.assertIsNone(main_guard_line(ast.parse(near_miss)), near_miss)

    def test_the_scan_reaches_the_real_suite(self) -> None:
        """The other half: a live predicate pointed at nothing proves nothing.

        Separate from the fixture above because they fail for different
        reasons. This one goes wrong when the glob or the directory moves, and
        it asserts the tree was found rather than anything about the shape of
        what is in it.
        """

        for folder in SUITE_DIRS:
            self.assertNotEqual(list(folder.glob("test_*.py")), [],
                                f"{folder.relative_to(REPO_ROOT)} was not reached")

    def test_the_scan_dirs_match_the_runner(self) -> None:
        """The runner's own list is the source; a fourth folder there fails here.

        sd:13610: it is also the list, in the order, the bash runner read from this `ls -S`.
        """

        discovered = runpy.run_path(str(REPO_ROOT / ".github/scripts/run-tests.py"))["test_modules"]()
        listed = subprocess.run(
            ["sh", "-c", "ls -S tests/test_*.py tests/sd_db/test_*.py dashboard/tests/test_*.py"], cwd=REPO_ROOT,
            capture_output=True, text=True, check=True, env={**os.environ, "LC_ALL": "C"}).stdout.split()
        self.assertEqual(discovered, [path.removesuffix(".py").replace("/", ".") for path in listed])
        self.assertEqual(sorted(discovered), sorted(
            ".".join(path.relative_to(REPO_ROOT).with_suffix("").parts) for path in runner_modules()))


def tracked_sources(root: pathlib.Path = REPO_ROOT) -> list[pathlib.Path]:
    """Every tracked Python source under `root`, found by asking git.

    `-z` and a NUL split rather than `.split()` on whitespace. Git prints a
    path containing a space *unquoted* -- `has space.py` arrives verbatim, not
    as `"has space.py"` -- so splitting on whitespace tore it into `has` and
    `space.py`. Neither of those is a file, the `is_file()` guard below dropped
    both, and the source left the scan with nothing printed and the run still
    green. That is the failure worth naming: not a wrong answer but a check
    that had quietly stopped covering a file while continuing to report
    success. No tracked path in this repository holds whitespace today, so this
    was latent rather than live; what it cost was that the first one added
    would have been skipped in silence.

    `--deduplicate` because the index holds an unmerged path once per merge
    stage and plain `ls-files` prints it once per stage, so a file being merged
    was parsed three times and named three times in one failure message. The
    verdict was never wrong here -- results are collected into lists and
    compared -- which is precisely why nothing ever surfaced it.

    Bytes, split on NUL before anything is decoded (sd:999, review-839).
    `text=True` applied universal newlines first, so a `\\r` in a tracked name
    arrived as `\\n` and the source was dropped like the spaced path above.
    `os.fsdecode` turns each name into the path the filesystem holds.

    `root` is the test seam and is kept off the callers below deliberately: the
    cases point the enumeration at a throwaway repository, because nothing
    about a clean checkout tells any of these behaviours apart.
    """

    listed = subprocess.run(
        ["git", "ls-files", "-z", "--deduplicate"],
        cwd=root, capture_output=True, check=True)
    found = []
    for raw in listed.stdout.split(b"\0"):
        if not raw:
            continue
        path = root / os.fsdecode(raw)
        if not path.is_file():
            continue
        if path.suffix == ".py":
            found.append(path)
            continue
        # The `bin/sd-*` commands carry no suffix; a shebang naming python
        # is what makes them python, and reading it is how the check finds
        # a command added later without being told about it.
        head = path.read_bytes()[:64]
        if head.startswith(b"#!") and b"python" in head:
            found.append(path)
    return found


class SourceWarningTests(unittest.TestCase):
    """No tracked source emits a `SyntaxWarning` when Python reads it.

    Found the ordinary way -- running `bin/sd` by hand printed an invalid
    escape sequence warning on every invocation, from a docstring written
    earlier the same day. The suite was green throughout, because warnings do
    not fail tests, and no reviewer saw it, because a warning appears when the
    tool is used rather than when the diff is read. Python 3.12 raised this
    class from DeprecationWarning and 3.15 makes it a SyntaxError, so the same
    docstring that only prints noise today stops the program later.

    Enumerated from `git ls-files` rather than from a list of the files that
    were wrong once.
    """

    def test_no_tracked_source_warns_when_python_reads_it(self) -> None:
        noisy = []
        for path in tracked_sources():
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                try:
                    ast.parse(path.read_text(encoding="utf-8"))
                except (SyntaxError, UnicodeDecodeError):
                    continue
            for warning in caught:
                if issubclass(warning.category, SyntaxWarning):
                    noisy.append(f"{path.relative_to(REPO_ROOT)}: {warning.message}")
        self.assertEqual(noisy, [], "\n".join(noisy))

    def test_the_source_scan_reaches_the_commands(self) -> None:
        """The control: an empty list would make the test above vacuous."""

        found = tracked_sources()
        self.assertNotEqual(found, [], "no tracked source was scanned")
        self.assertIn(REPO_ROOT / "bin" / "sd", found, "the main entry point was not scanned")


def _git(root: pathlib.Path):
    """A git runner bound to `root`.

    Identity and signing are passed per invocation rather than read from the
    machine, so neither fixture fails on a host with no `user.email` or one
    that signs every commit.
    """

    def run(*argv: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-c", "user.email=shape@example.invalid",
             "-c", "user.name=suite shape", "-c", "commit.gpgsign=false", *argv],
            cwd=root, capture_output=True, text=True, check=check)

    return run


def _repo_with_a_source_being_merged(root: pathlib.Path) -> None:
    """Leave `root` holding `f.py` unmerged in the index, resolved on disk.

    A real merge rather than a hand-built index: the three stages have to come
    from git's own conflict machinery, or the fixture restates the belief under
    test instead of evidencing it.

    The working tree is then repaired and deliberately not staged, because that
    is the state this is actually met in -- the conflict has been fixed in the
    editor, the file on disk is valid Python again so nothing warns about it,
    and the index still carries three stages until somebody runs `git add`.
    """

    git = _git(root)
    source = root / "f.py"
    git("init", "-q", "-b", "main", ".")
    source.write_text("VALUE = 0\n")
    git("add", "f.py")
    git("commit", "-qm", "base")
    git("checkout", "-q", "-b", "other")
    source.write_text("VALUE = 1\n")
    git("commit", "-qam", "other")
    git("checkout", "-q", "main")
    source.write_text("VALUE = 2\n")
    git("commit", "-qam", "mine")
    git("merge", "other", check=False)
    source.write_text("VALUE = 3\n")  # resolved in the editor, left unstaged


def _repo_with_a_spaced_path(root: pathlib.Path) -> None:
    """Leave `root` tracking `has space.py` beside an ordinary source.

    The second file is the point of the pair: it is what keeps the scan
    looking healthy while the first one is being dropped.
    """

    git = _git(root)
    (root / "has space.py").write_text("SPACED = True\n")
    (root / "plain.py").write_text("PLAIN = True\n")
    git("init", "-q", "-b", "main", ".")
    git("add", "-A")
    git("commit", "-qm", "base")


class EnumerationTests(unittest.TestCase):
    """What `tracked_sources` reports when a name or an index is unusual.

    Nothing about a clean checkout separates the fixed behaviour from the
    broken one, so each case builds a real repository and asserts its premise
    before its conclusion. Drop a premise and the conclusion would pass against
    any ordinary repository, which is how both of these survived.
    """

    def test_a_path_with_a_space_arrives_once_and_whole(self) -> None:
        """The unconditional defect of the two, and the one that loses a file.

        Splitting git's output on whitespace turns one real path into two that
        do not exist. The `is_file()` guard then drops both, so the source is
        not reported wrongly -- it is not reported at all, while the scan goes
        on looking healthy because the other file is still in the list.
        """

        with tempfile.TemporaryDirectory() as home:
            root = pathlib.Path(home)
            _repo_with_a_spaced_path(root)

            raw = subprocess.run(
                # ls-files-form: plain -- git's own unadorned output is the subject
                ["git", "ls-files"], cwd=root,
                capture_output=True, text=True, check=True).stdout
            self.assertIn(
                "has space.py\n", raw,
                "this git quoted the spaced path instead of printing it "
                "plainly, so the defect is not reproduced here; say so rather "
                "than deleting the case")
            self.assertEqual(
                raw.split(), ["has", "space.py", "plain.py"],
                "whitespace splitting no longer tears the path in two, so the "
                "assertion below would prove nothing")
            self.assertFalse(
                (root / "has").exists() or (root / "space.py").exists(),
                "both fragments must be nonexistent paths; that is what makes "
                "the file's disappearance silent rather than an error")

            self.assertEqual(
                tracked_sources(root=root),
                [root / "has space.py", root / "plain.py"],
                "a tracked path containing a space was split into two "
                "nonexistent paths and dropped, so the source left the scan "
                "with nothing printed and the run still green")

    def test_a_path_with_a_carriage_return_arrives_whole(self) -> None:
        """sd:999 (review-839). The NUL split comes before any decoding.

        `text=True` decodes with universal newlines, so a `\\r` inside a
        tracked name arrived as `\\n`, named no file, and the `is_file()`
        guard dropped the source in silence. Git permits the byte in a path.
        Reading bytes, splitting on NUL and decoding each name with
        `os.fsdecode` keeps the name git reported.
        """

        with tempfile.TemporaryDirectory() as home:
            root = pathlib.Path(home)
            git = _git(root)
            (root / "carriage\rreturn.py").write_text("CR = True\n")
            git("init", "-q", "-b", "main", ".")
            git("add", "-A")
            git("commit", "-qm", "base")

            self.assertEqual(tracked_sources(root=root), [root / "carriage\rreturn.py"])

    def test_a_source_being_merged_arrives_once(self) -> None:
        """An unmerged path must arrive once, not once per merge stage.

        Cosmetic, and recorded as such: these results are collected into lists
        and compared, so no verdict moves. What moves is the failure message,
        which names the file being merged three times to a reader who is
        already looking for what they just broke.
        """

        with tempfile.TemporaryDirectory() as home:
            root = pathlib.Path(home)
            _repo_with_a_source_being_merged(root)

            stages = subprocess.run(
                ["git", "ls-files", "-u", "--", "f.py"], cwd=root,
                capture_output=True, text=True, check=True).stdout
            self.assertEqual(
                [line.split("\t")[0].split()[-1] for line in stages.splitlines()],
                ["1", "2", "3"],
                "the fixture did not leave an unmerged index, so the case "
                "below proves nothing")

            repeated = subprocess.run(
                # ls-files-form: plain -- the repetition is what this asserts
                ["git", "ls-files", "-z", "--", "f.py"], cwd=root,
                capture_output=True, text=True, check=True).stdout
            self.assertEqual(
                [name for name in repeated.split("\0") if name],
                ["f.py", "f.py", "f.py"],
                "this git no longer repeats an unmerged path; if that is now "
                "the default, say so here rather than deleting the case")

            self.assertEqual(
                tracked_sources(root=root), [root / "f.py"],
                "a file being merged joined the scan once per merge stage, so "
                "it is parsed three times and named three times in one report")

    def test_the_seam_reads_the_repository_it_is_pointed_at(self) -> None:
        """`root` must move the enumeration, not merely be accepted.

        A seam that were ignored would let both cases above read this
        repository, find neither a spaced path nor a conflict, and pass
        whatever the helper does.
        """

        with tempfile.TemporaryDirectory() as home:
            root = pathlib.Path(home)
            _repo_with_a_spaced_path(root)
            self.assertEqual(tracked_sources(root=root),
                             [root / "has space.py", root / "plain.py"])
            self.assertNotIn(root / "plain.py", tracked_sources())


# -- tests that cannot fail ------------------------------------------------
#
# A second shape problem, found the same way the first one was: by accident.
# `test_the_build_is_reproducible` built a wheel twice and asserted the two
# artifacts matched. Both builds landed inside the same second, so the clock
# the builder was wrongly stamping into the archive read the same both times
# and the artifacts agreed -- while the defect the test is named for was
# present throughout. A concurrent run that straddled a second boundary found
# it; the test never could.
#
# The heuristic that catches this by eye is in `skills/sd-review/references/procedure.md`:
# for any assertion that two things are equal, name what would have to differ
# for it to fail. If the answer is "a clock tick", "a filesystem ordering" or
# "nothing", the test is decorative.
#
# What follows mechanises the "nothing" answer only, and says so rather than
# implying more. Whether two *different* expressions can differ at run time is
# not decidable from the source -- that is the wheel case, and no check here
# would have caught it. What is decidable is an assertion whose two operands
# are the same expression, an assertion whose operands are all literals, and a
# test that reaches no assertion at all. Those are the flagrant forms, the
# corpus carries none of the first two today, and a gate that is empty on the
# day it lands is a guard rather than a negotiation.
#
# That "none today" is a measurement and it is only as good as the reader that
# took it. The first one read `node.args`, which is not where an assertion's
# operands are: `assertTrue(True, explain())` had its message counted as an
# operand, `assertEqual(first=1, second=1)` presented no positional arguments
# at all, and `assertEqual(x, x, 'message')` offered three operands to a rule
# written for two -- three fixed assertions, none of them reported. It also
# stopped folding at `ast.Constant`, so `assertEqual(2 + 2, 4)` read as a live
# comparison. `comparands` and `_operands` below take the arity and the
# message position from each method's own signature instead, and `_is_literal`
# folds through the operators. Re-measured that way the corpus still carries
# none, and every comparing assertion in it was readable -- no count is quoted
# here because it moves with every test anyone adds, and a recited number that
# nobody re-derives is the defect two doors down. It is enforced rather than
# recited: `test_the_assertion_scan_reaches_the_real_suite` counts what the
# reader actually read and fails if that collapses, because a reader answering
# "unreadable" to everything would report the same clean zero having examined
# nothing at all.

#: Every assertion `unittest.TestCase` defines, read off the class instead of
#: listed. A list would drift from the standard library, and it would also have
#: to be kept from matching this suite's own `assert_fails` and
#: `assert_refused` helpers -- real assertions, but ones whose operands are the
#: helper's arguments rather than the two things being compared, so reading
#: them the way this does would report fifty-six false alarms. It does not
#: catch `fail`, which takes a message and compares nothing.
TESTCASE_ASSERTIONS = frozenset(
    name for name in dir(unittest.TestCase) if name.startswith("assert"))

#: The assertions that take their subject in a `with` block or behind a
#: callable, so their first two arguments are not two things being compared.
#: `assertRaises(ValueError, f, f)` hands `f` over twice for reasons that have
#: nothing to do with equality, and `assertLogs("pkg", "INFO")` takes two
#: literals as a matter of course.
CONTEXTUAL_ASSERTIONS = frozenset({
    "assertRaises", "assertRaisesRegex", "assertWarns", "assertWarnsRegex",
    "assertLogs", "assertNoLogs"})

COMPARING_ASSERTIONS = TESTCASE_ASSERTIONS - CONTEXTUAL_ASSERTIONS

#: Tests whose only claim is that the call under them did not raise. That is a
#: real claim and this one is making it deliberately -- an installer that
#: survives a missing `git` -- so this is a register, not a debt list. It
#: earns its place by making the claim explicit: a test arrives here by a
#: change that says in its commit message why it asserts nothing, and
#: `test_every_registered_silent_test_is_still_silent` deletes the entry's
#: cover the moment somebody gives the test a real assertion, or the test
#: goes: the second entry, a ledger write that stayed silent when its
#: destination was unwritable, left with `tests/test_sd_ledger.py` at sd:719
#: step 9 (2026-09-16).
ASSERTS_ONLY_THAT_IT_RAN = frozenset({
    "test_sd_install.py::ExcludesTests::test_a_missing_git_binary_is_survivable",
})


def _self_call(node: ast.AST) -> str | None:
    """The method name in a `self.NAME(...)` call, if `node` is one."""

    if not isinstance(node, ast.Call):
        return None
    function = node.func
    if (isinstance(function, ast.Attribute)
            and isinstance(function.value, ast.Name)
            and function.value.id == "self"):
        return function.attr
    return None


def _assertion_call(node: ast.AST) -> str | None:
    """The name of any `*.assert*(...)` call, whatever it is called on.

    Wider than `self.assert...` on purpose. A mock's
    `assert_called_once_with` is an assertion by any reading, and a test
    carrying nothing else is asserting something real -- reading only `self`
    reported three such tests as claimless.
    """

    if not isinstance(node, ast.Call):
        return None
    function = node.func
    if isinstance(function, ast.Attribute) and function.attr.startswith("assert"):
        return function.attr
    return None


def _is_literal(node: ast.AST) -> bool:
    """Whether `node`'s value is fixed by the source, with no name read.

    Constants, containers of constants, and the operators that fold over them.
    `assertEqual(2 + 2, 4)` and `assertEqual('wheel-1.0.whl', 'w-1.0.whl2'[:9])`
    reach no code under test either, and reading only `ast.Constant` at the top
    let both through -- the arithmetic is the source asking itself a question
    however many operators it is spelled with. A comparison, `and`/`or` and
    `not` fold the same way (sd:999, review-875): `assertTrue(1 == 1)` and
    `assertTrue(not False)` reach no code either.
    """

    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(_is_literal(element) for element in node.elts)
    if isinstance(node, ast.Dict):
        # `strict=True`: an `ast.Dict` holds one key per value, with `None` in
        # the key slot for a `**spread`, so a length mismatch is a malformed
        # tree rather than something to silently read the shorter half of.
        return all(_is_literal(part)
                   for pair in zip(node.keys, node.values, strict=True)
                   for part in pair if part is not None)
    if isinstance(node, ast.UnaryOp):
        return _is_literal(node.operand)
    if isinstance(node, ast.BinOp):
        return _is_literal(node.left) and _is_literal(node.right)
    if isinstance(node, ast.BoolOp):
        return all(_is_literal(value) for value in node.values)
    if isinstance(node, ast.Compare):
        return _is_literal(node.left) and all(_is_literal(part) for part in node.comparators)
    if isinstance(node, ast.Subscript):
        return _is_literal(node.value) and _is_literal(node.slice)
    if isinstance(node, ast.Slice):
        return all(part is None or _is_literal(part)
                   for part in (node.lower, node.upper, node.step))
    return False


@functools.cache
def comparands(name: str) -> tuple[str, ...]:
    """The parameters of `unittest.TestCase.NAME` that name a thing compared.

    Read from the method's own signature rather than assumed from argument
    position, because every `assert*` takes a trailing `msg` and every one of
    them accepts its operands by keyword. Reading `node.args` positionally got
    all three shapes wrong: `assertTrue(True, built())` had the message counted
    as an operand, so "all literals" was false and the unconditional truth
    passed; `assertEqual(first=1, second=1)` presented no positional arguments
    at all, so the rule short-circuited on an empty list; and
    `assertEqual(x, x, 'message')` offered three operands to a check written
    for two.

    The required parameters are the compared ones: `msg`, and
    `assertAlmostEqual`'s `places`/`delta` and `assertSequenceEqual`'s
    `seq_type`, all carry defaults and none of them is a subject. `self` is
    dropped by position; it is the only parameter that cannot be passed here.
    """

    try:
        signature = inspect.signature(getattr(unittest.TestCase, name))
    except (AttributeError, TypeError, ValueError):  # pragma: no cover - defensive
        return ()
    return tuple(
        parameter.name
        for parameter in list(signature.parameters.values())[1:]
        if parameter.default is inspect.Parameter.empty
        and parameter.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD)


def _operands(name: str, node: ast.Call) -> list[ast.expr] | None:
    """The expression bound to each compared parameter of `node`, in order.

    `None` when the call cannot be read with confidence, which is the direction
    this whole check errs in: an unknown vocabulary, a `*args` or `**kwargs`
    spread that hides which expression lands where, or a call that supplies
    fewer subjects than the signature requires and so would not run anyway.
    """

    parameters = comparands(name)
    if not parameters:
        return None
    if any(isinstance(argument, ast.Starred) for argument in node.args):
        return None
    if any(keyword.arg is None for keyword in node.keywords):
        return None
    # `strict=False` is the point rather than an omission: the truncation is
    # what drops a trailing `msg` passed positionally, and the short side is
    # equally allowed -- an operand given by keyword leaves `node.args` shorter
    # than `parameters`, and the length check below is what rejects a call that
    # really is missing one.
    bound = dict(zip(parameters, node.args, strict=False))
    bound.update({keyword.arg: keyword.value for keyword in node.keywords
                  if keyword.arg in parameters})
    if len(bound) != len(parameters):
        return None
    return [bound[parameter] for parameter in parameters]


def methods(tree: ast.Module):
    """Every method of every class in `tree`, as `(class name, node)`.

    `ast.walk` rather than `tree.body`, so a class nested inside another one
    is reached. Nesting is how a harness gets hidden from `unittest discover`,
    and a test that cannot fail is no better for being hard to find.
    """

    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        for member in node.body:
            if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                yield node.name, member


#: The comparisons whose two sides are interchangeable, so the same expression
#: on both sides settles the verdict: `x == x` cannot fail, `x is not x`
#: cannot pass.
#: The comparisons whose verdict on a name and itself is fixed. Identity
#: is: `x is x` holds for any object. Equality is not: NaN is not equal to
#: itself, and `__eq__` may say anything (review round 1 on sd:999).
IDENTITY_COMPARISONS = (ast.Is, ast.IsNot)


def _settled_assert(node: ast.Assert) -> str | None:
    """Why an `assert` statement's verdict is fixed by its source, or `None`.

    The statement form of the two shapes below (sd:999, review-865): the
    calls were read and `assert True` was not. A falsy constant is not a
    finding. `assert False, "unreachable"` is the statement spelling of
    `self.fail()`, which this check already leaves alone.
    """

    test = node.test
    if isinstance(test, ast.Constant) and not test.value:
        return None
    # A plain name only: a call or an attribute evaluates once per side, and
    # `next(values) != next(values)` or a property may differ.
    if (isinstance(test, ast.Compare) and len(test.ops) == 1
            and isinstance(test.ops[0], IDENTITY_COMPARISONS)
            and isinstance(test.left, ast.Name)
            and isinstance(test.comparators[0], ast.Name)
            and test.left.id == test.comparators[0].id):
        return f"assert compares {test.left.id} with itself"
    if _is_literal(test):
        return "assert tests only literals"
    return None


def decorative_assertions(tree: ast.Module) -> list[str]:
    """Assertions in `tree` whose verdict its own source already fixes.

    Two shapes. The same expression on both sides of a comparison -- the
    answer to "what would have to differ for this to fail" is "nothing", and
    that holds whichever way the assertion points: `assertEqual(x, x)` can
    never fail and `assertNotEqual(x, x)` can never pass. And an assertion all
    of whose operands are literals, which asks the source about itself and
    reaches no code under test at all.

    The operands are the ones the method's signature names (`_operands`), not
    the positional arguments. The message is not an operand, and an operand
    does not stop being one for being passed by keyword. An `assert`
    statement is read by `_settled_assert`.
    """

    found = []
    for class_name, function in methods(tree):
        for node in ast.walk(function):
            if isinstance(node, ast.Assert):
                if (reason := _settled_assert(node)) is not None:
                    found.append(f"{class_name}.{function.name} line {node.lineno}: {reason}")
                continue
            name = _assertion_call(node)
            if name not in COMPARING_ASSERTIONS or not isinstance(node, ast.Call):
                continue
            operands = _operands(name, node)
            if operands is None:
                continue
            where = f"{class_name}.{function.name} line {node.lineno}"
            source = [ast.unparse(operand) for operand in operands]
            if len(source) >= 2 and source[0] == source[1]:
                found.append(f"{where}: {name} compares {source[0]} with itself")
            elif all(_is_literal(operand) for operand in operands):
                found.append(f"{where}: {name} compares only literals")
    return found


def asserting(tree: ast.Module) -> frozenset[str]:
    """Method names in `tree` that reach an assertion, directly or through one.

    Resolution is by name across the whole module rather than up a class's
    bases, which over-approximates: two classes with a same-named helper,
    one of which asserts, clear each other. That direction is deliberate.
    This is looking for the test that claims nothing whatever, and a check
    that cried wolf at every harness delegating to `self.case(...)` would be
    turned off long before it caught one.
    """

    direct: set[str] = set()
    delegates: dict[str, set[str]] = {}
    for _class_name, function in methods(tree):
        targets = delegates.setdefault(function.name, set())
        for node in ast.walk(function):
            helper = _self_call(node)
            # `self.fail(...)` is the most explicit assertion there is and it
            # is the one `TESTCASE_ASSERTIONS` cannot see, because the name
            # does not begin with `assert`. Leaving it out reported two tests
            # that fail on purpose as tests that claim nothing.
            if (isinstance(node, ast.Assert)
                    or _assertion_call(node) is not None
                    or helper == "fail"):
                direct.add(function.name)
            if helper is not None:
                targets.add(helper)
    growing = True
    while growing:
        growing = False
        for name, targets in delegates.items():
            if name not in direct and targets & direct:
                direct.add(name)
                growing = True
    return frozenset(direct)


def claimless_tests(path: pathlib.Path, tree: ast.Module) -> list[str]:
    """Keys of the `test_*` methods in `tree` that reach no assertion at all."""

    reached = asserting(tree)
    return [f"{path.name}::{class_name}::{function.name}"
            for class_name, function in methods(tree)
            if function.name.startswith("test") and function.name not in reached]


def suite_modules() -> list[pathlib.Path]:
    """The test modules this check reads: `tests/test_*.py` on disk.

    The filesystem, not `git ls-files`, and the difference matters here in the
    opposite direction to everywhere else in this file. `tracked_sources`
    above asks the index because it is measuring what the repository ships.
    This is measuring what *runs*, and what runs is what discovery finds on
    disk: a module that is present but untracked executes and would otherwise
    be exempt from the one check asking whether its tests can fail. A tracked
    module that is missing from the checkout runs nowhere and is nothing this
    can speak for. Its neighbour
    `test_no_module_defines_anything_after_its_runner_block` globs for the
    same reason.
    """

    return sorted(TESTS.glob("test_*.py"))


#: Parsed once and shared by the three checks below, which would otherwise
#: read and parse every module in the suite three times over for one answer.
_PARSED: dict[pathlib.Path, ast.Module] = {}


def parsed(path: pathlib.Path) -> ast.Module:
    """`path`, parsed, from the cache if it has been read already."""

    if path not in _PARSED:
        _PARSED[path] = ast.parse(path.read_text(encoding="utf-8"))
    return _PARSED[path]


#: The claimless set, computed once. Two checks below want it -- one asks
#: whether anything new has arrived, the other whether anything registered has
#: left -- and they are separate tests because they fail for opposite reasons,
#: not because the sweep is worth running twice.
_CLAIMLESS: set[str] = set()


def claimless_suite() -> frozenset[str]:
    """Every test in `tests/` that reaches no assertion, keyed and cached."""

    if not _CLAIMLESS:
        for path in suite_modules():
            _CLAIMLESS.update(claimless_tests(path, parsed(path)))
    return frozenset(_CLAIMLESS)


class AssertionsCanFail(unittest.TestCase):
    """No test in this suite is satisfied by its own source.

    The narrow half of the concern behind `sd:434`, mechanised. Claiming more
    than that would be the same defect one level up, so: the wide half is an
    assertion satisfied by the *environment* rather than by the code under
    test, and neither this nor any static check reaches it.

    It is not merely a reading task either, which is the part worth writing
    down because it is the part that sounds wrong. The instance this
    repository actually has -- a process-group test that passed against a
    mutant replacing `os.killpg` with `proc.kill()`, printing `Ran 1 test in
    10.992s / OK` while the child it was supposed to have killed kept running
    -- was found by mutation, and looked correct by every other method. It
    passed, it was named well, it exercised the right module, and its
    operands came from the code under test. Nothing here would have flagged
    it and nor would a careful reader.

    So what these three checks are is the cheap sweep that runs on every
    change, not the instrument. `skills/sd-review/references/procedure.md` carries the
    instrument: when a test exists to catch a specific defect, put that defect
    in and watch it go red.
    """

    def test_no_assertion_is_settled_by_its_own_operands(self) -> None:
        decorative = []
        for path in suite_modules():
            decorative += [f"{path.name}: {finding}"
                           for finding in decorative_assertions(parsed(path))]
        self.assertEqual(decorative, [], "\n".join([
            "Assertions whose verdict the source already fixes:",
            *decorative,
            "Give each one an operand that comes from the code under test. "
            "This is not a list to append to."]))

    def test_every_test_reaches_an_assertion(self) -> None:
        unregistered = sorted(claimless_suite() - ASSERTS_ONLY_THAT_IT_RAN)
        self.assertEqual(unregistered, [], "\n".join([
            "Tests that reach no assertion, so the only thing they claim is "
            "that the call did not raise:",
            *unregistered,
            "Assert what the call produced. If not raising really is the "
            "whole claim, add the key to ASSERTS_ONLY_THAT_IT_RAN and say why "
            "in the commit message."]))

    def test_every_registered_silent_test_is_still_silent(self) -> None:
        """The register may only shrink, which is what keeps it from rotting.

        An entry that has since grown a real assertion is cover nobody needs,
        and cover nobody needs is what a later claimless test inherits.
        """

        stale = sorted(ASSERTS_ONLY_THAT_IT_RAN - claimless_suite())
        self.assertEqual(stale, [], "\n".join([
            "These now assert something, or have moved. Delete the entries:",
            *stale]))

    def test_the_predicates_recognise_the_shapes_and_reject_the_near_misses(self) -> None:
        """The control, as fixtures: the suite being clean proves nothing.

        Predicates that answered "no finding" to everything would pass the two
        checks above over a suite of offenders. The near-misses are the ones
        the first draft got wrong: `self.fail("...")` and the helpers named
        `assert_fails` and `assert_refused`, all of which take literals as a
        matter of course, and `assertRaises`, which repeats a callable.
        """

        def findings(statement: str) -> list[str]:
            return decorative_assertions(ast.parse(
                f"class T:\n    def test_x(self):\n        {statement}\n"))

        for settled in ("self.assertEqual(built(), built())",
                        "self.assertNotEqual(value, value)",
                        "self.assertEqual(1, 1)",
                        "self.assertTrue(True)",
                        "self.assertIn('a', ('a', 'b'))",
                        # The three shapes a positional read of `node.args`
                        # let through: a message counted as an operand, an
                        # all-keyword call with no positional arguments at
                        # all, and a message offered to the self-same check
                        # as a third operand.
                        "self.assertTrue(True, dynamic_message)",
                        "self.assertEqual(first=1, second=1)",
                        "self.assertEqual(built(), built(), dynamic_message)",
                        # And the two an `ast.Constant`-only reading missed.
                        "self.assertEqual(2 + 2, 4)",
                        "self.assertEqual('wheel-1.0.whl', 'wheel-1.0.whl2'[:13])"):
            self.assertEqual(len(findings(settled)), 1, settled)
        for near_miss in ("self.fail('never posts')",
                          "self.assert_fails('every work item has a prd.md')",
                          "self.assert_refused('{\"rank\": 1}', 'what')",
                          "self.assertRaises(ValueError, build, build)",
                          "self.assertLogs('sd', 'INFO')",
                          "self.assertEqual(read(path), 'x')",
                          "self.assertEqual(left, right, 'message')",
                          # A literal in a parameter that is not an operand:
                          # the message, and `assertAlmostEqual`'s `places`.
                          # Both carry defaults, so neither is a subject.
                          "self.assertTrue(ready, 'the queue never drained')",
                          "self.assertAlmostEqual(measured, 1.0, places=3)",
                          # An operand by keyword is still an operand.
                          "self.assertEqual(first=read(path), second='x')",
                          # Folding stops at the first name: a subscript of a
                          # variable reads the code under test.
                          "self.assertEqual(rows[0], 'x')",
                          # A spread hides which expression lands where, so
                          # the call is not read rather than read wrongly.
                          "self.assertEqual(*pair)"):
            self.assertEqual(findings(near_miss), [], near_miss)

    def test_a_bare_assert_and_a_folded_literal_are_read_too(self) -> None:
        """sd:999 (review-865, review-875). Two shapes the predicate did not see.

        `decorative_assertions` read only `*.assert*()` calls, so the
        statement form -- `assert True`, `assert 1 == 1`, `assert x is x` --
        passed whatever it held. And `_is_literal` folded arithmetic and
        subscripts but not a comparison, a boolean or `not`, so
        `assertTrue(1 == 1)` and `assertTrue(not False)` passed too. Each line
        below is settled by its own source. `assert False` stays legal: it
        is the statement spelling of `self.fail()`.
        """

        def findings(statement: str) -> list[str]:
            return decorative_assertions(ast.parse(
                f"class T:\n    def test_x(self):\n        {statement}\n"))

        for settled in ("assert True",
                        "assert 1 == 1",
                        "assert value is not value",
                        "assert value is value",
                        "assert (1, 2)",
                        "self.assertTrue(1 == 1)",
                        "self.assertTrue(not False)",
                        "self.assertTrue(True and True)",
                        "self.assertFalse(1 in (2, 3))"):
            with self.subTest(settled=settled):
                self.assertEqual(len(findings(settled)), 1, settled)
        for near_miss in ("assert False, 'unreachable'",
                          "assert read(path) == 'x'",
                          "assert left == right",
                          "assert value",
                          "assert 1 < limit",
                          "self.assertTrue(not ready)",
                          "self.assertTrue(read(path) == 'x')",
                          # Each side evaluates on its own, and NaN is not
                          # equal to itself (review round 1).
                          "assert built() == built()",
                          "assert next(values) != next(values)",
                          "assert value != value",
                          "assert value == value",
                          "assert item.size is item.size"):
            with self.subTest(near_miss=near_miss):
                self.assertEqual(findings(near_miss), [], near_miss)

    def test_the_operand_reader_takes_its_arity_from_the_signature(self) -> None:
        """The predicate's own input, asserted directly.

        `comparands` answering `()` to everything would make `_operands`
        return `None` for every call in the suite, and the sweep above would
        report a clean zero having read nothing at all. That failure is
        invisible from the findings, which are empty either way, so the
        vocabulary is checked against `unittest.TestCase` itself.
        """

        self.assertEqual(comparands("assertEqual"), ("first", "second"))
        self.assertEqual(comparands("assertTrue"), ("expr",))
        self.assertEqual(comparands("assertIn"), ("member", "container"))
        # `places`, `delta` and `seq_type` carry defaults, like `msg`.
        self.assertEqual(comparands("assertAlmostEqual"), ("first", "second"))
        self.assertEqual(comparands("assertSequenceEqual"), ("seq1", "seq2"))
        for name in COMPARING_ASSERTIONS:
            self.assertNotIn("msg", comparands(name), name)
            self.assertNotEqual(comparands(name), (), name)

    def test_the_reachability_predicate_follows_helpers_and_mocks(self) -> None:
        """The other control, for the other check, failing for other reasons."""

        def claimless(source: str) -> list[str]:
            return claimless_tests(pathlib.Path("fixture.py"), ast.parse(source))

        self.assertEqual(
            claimless("class T:\n    def test_x(self):\n        do_the_thing()\n"),
            ["fixture.py::T::test_x"])
        for asserting_somehow in ("self.assertEqual(f(), 1)",
                                  "assert f()",
                                  "self.launchd.restart.assert_called_once_with(1)",
                                  "self.branch_mark_case('origin.git')"):
            self.assertEqual(claimless(
                "class T:\n"
                f"    def test_x(self):\n        {asserting_somehow}\n"
                "    def branch_mark_case(self, remote):\n"
                "        self.assertTrue(remote)\n"), [], asserting_somehow)

    def test_the_assertion_scan_reaches_the_real_suite(self) -> None:
        """The third control: live predicates pointed at nothing prove nothing.

        Separate from the fixtures because it fails for a different reason --
        this one goes wrong when the glob or the directory moves, and it
        asserts that test methods were found rather than anything about them.
        """

        counted = 0
        read = 0
        unreadable = 0
        for path in suite_modules():
            for _class_name, function in methods(parsed(path)):
                counted += function.name.startswith("test")
                for node in ast.walk(function):
                    name = _assertion_call(node)
                    if name not in COMPARING_ASSERTIONS or not isinstance(node, ast.Call):
                        continue
                    if _operands(name, node) is None:
                        unreadable += 1
                    else:
                        read += 1
        self.assertNotEqual(suite_modules(), [], "the suite was not reached")
        self.assertGreater(counted, 500,
                           "far fewer test methods were parsed than this suite "
                           "holds, so the checks above swept almost nothing")
        self.assertGreater(read, 1_000,
                           "almost no assertion in the suite had its operands "
                           "read, so the clean sweep above examined nothing")
        self.assertLess(unreadable, read // 100,
                        f"{unreadable} of {read + unreadable} assertions could "
                        "not be read; the reader is skipping a shape this "
                        "suite uses, and every skip is a finding not reported")


if __name__ == "__main__":
    unittest.main()
