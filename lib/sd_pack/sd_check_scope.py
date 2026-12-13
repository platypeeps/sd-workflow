"""A repository's declared docs-only check scope (sd:2072).

A Markdown-only change ran the whole repository check twice, once at prepare
and once at the merge gate. A repository may declare which paths are
documentation and which command checks them, as the `check_scope` declaration
on its repo row (sd:5109; `.github/sd-check-scope.json` held it before):

    sd db repo declare PATH check_scope \
        '{"schema_version": 1, "docs_paths": ["docs/**", "*.md"], "docs_command": ["make", "docs-check"]}'

When every path changed between the merge base and the head matches a
`docs_paths` glob, `sd-check --base REF` runs only `docs_command`. Anything
else runs the full check, and so does a change to a file that decides what the
check is: a Makefile, the file the entrypoints were detected from,
`CLAUDE.local.md`, and any repository file a check command names in its argv.
No declaration, no `--base` and an empty diff run the full check: the scope
only ever narrows what runs when every condition for narrowing holds.
A declaration that does not parse, a database that does not answer and a
declared repository's `--base` that names no commit are usage errors, not a
full check (sd:2863): `sd-check` names the fault and runs nothing.

An optional `docs_tools` lists every executable the docs command reaches, the
shell included, by bare name on `PATH`, such as `["sh", "python3"]` (sd:2881). A hub that accepts a
satellite's docs-only pass then compares those tools and the command's own,
not the compilers a full check may run. Without it the hub compares them all:
`make docs-gate` can reach `cargo` through `cargo doc` or a doctest.

Globs are `glob.translate` globs: `*` stays inside one path segment, `**`
spans segments, and a leading dot is matched like any other character.
"""

from __future__ import annotations

import glob
import pathlib
import re
from dataclasses import dataclass, field

import sd_lib

#: How every message names the declaration.
DECLARATION = "the check_scope declaration"
FIELDS = {"schema_version", "docs_paths", "docs_command"}
OPTIONAL_FIELDS = {"docs_tools"}
FULL = "full"
DOCS_ONLY = "docs-only"
NO_BASE = "no --base given"
#: Set to the merge base for every command a run with `--base` starts, unset otherwise (sd:11313):
#: the pack's Makefile narrows the gate's test run to the paths changed since it.
FORK_VARIABLE = "SD_CHECK_FORK"
#: Build files that decide what a check runs, wherever they sit.
BUILD_FILES = re.compile(r"(?:^|/)(?:[Mm]akefile|GNUmakefile|[^/]*\.mk)$")


class DeclarationError(ValueError):
    """The declaration exists and does not say what it must."""


class MissingBase(ValueError):
    """`--base` names no commit, so no merge base can say what changed (sd:2863)."""


@dataclass(frozen=True)
class Scope:
    """What `sd-check` runs, and why; `fork` is the merge base the diff started from."""

    mode: str
    reason: str
    fork: str | None = None
    command: tuple[str, ...] = ()
    paths: tuple[str, ...] = field(default_factory=tuple)
    #: The declaration's `docs_tools` in a docs-only scope; None when it declares none.
    tools: tuple[str, ...] | None = None

    def as_report(self) -> dict[str, object]:
        return {"mode": self.mode, "reason": self.reason, "fork": self.fork,
                "command": list(self.command) or None, "paths": len(self.paths)}


def declaration(root: pathlib.Path) -> tuple[list[str], list[str], list[str] | None] | None:
    """`(docs_paths, docs_command, docs_tools or None)` from the repo row, None when it declares none.

    `DeclarationError` when the declaration is malformed or the database does not answer:
    either way nothing narrows the check.
    """
    try:
        value = sd_lib.repo_declaration(root, "check_scope")
    except sd_lib.DatabaseUnreadable as error:
        raise DeclarationError(f"{DECLARATION} cannot be read: {error}") from None
    return None if value is None else parse_declaration(value)


def parse_declaration(value: object) -> tuple[list[str], list[str], list[str] | None]:
    """The declaration's object, checked; `DeclarationError` naming the fault otherwise."""
    if (not isinstance(value, dict) or not FIELDS <= set(value) <= FIELDS | OPTIONAL_FIELDS
            or value.get("schema_version") != 1 or isinstance(value.get("schema_version"), bool)):
        raise DeclarationError(f"{DECLARATION} needs exactly {sorted(FIELDS)}, optionally {sorted(OPTIONAL_FIELDS)}, "
                               "with schema_version 1")
    for name in ("docs_paths", "docs_command"):
        entries = value[name]
        if not isinstance(entries, list) or not entries or any(not isinstance(v, str) or not v for v in entries):
            raise DeclarationError(f"{DECLARATION}: {name} must be a non-empty list of non-empty strings")
    tools = value.get("docs_tools")
    # A bare name resolves on `PATH`, where the binding hashes it; a path names a file no binding covers (sd:2881).
    if tools is not None and (not isinstance(tools, list)
                              or any(not isinstance(v, str) or not v or "/" in v or v in (".", "..") for v in tools)):
        raise DeclarationError(f"{DECLARATION}: docs_tools must be a list of bare command names, resolved on PATH")
    try:
        matcher(list(value["docs_paths"]))
    except (re.error, ValueError) as error:
        raise DeclarationError(f"{DECLARATION}: docs_paths holds a glob that does not compile: {error}") from None
    return list(value["docs_paths"]), list(value["docs_command"]), None if tools is None else list(tools)


def matcher(patterns: list[str]) -> re.Pattern[str]:
    return re.compile("|".join(glob.translate(pattern, recursive=True, include_hidden=True) for pattern in patterns))


def range_paths(root: pathlib.Path, fork: str) -> list[str] | None:
    """Every path the range touches, both sides of a rename; None when git cannot say.

    The net diff, and each path a commit in the range touches (a merge: what
    it changed against all its parents). A stale local base gives an older
    fork, and a topic that restores a file newer main changed has no net diff
    for it; the commits from that fork still name it, so a stale base widens
    the scope and never narrows it (sd:11313 review).
    """
    listed = sd_lib.git_output(["diff", "--name-only", "--no-renames", "-z", f"{fork}..HEAD"], root)
    logged = sd_lib.git_output(["log", "--cc", "--no-renames", "--name-only", "-z", "--format=",
                                f"{fork}..HEAD", "--"], root)
    if listed is None or logged is None:
        return None
    return sorted({path.strip("\n") for path in f"{listed}\0{logged}".split("\0") if path.strip("\n")})


def named_files(commands: list[list[str]]) -> set[str]:
    """Repository-relative files a command line names: `sh scripts/x.sh` names `scripts/x.sh`."""
    named = set()
    for argv in commands:
        for word in argv:
            relative = pathlib.PurePosixPath(word)
            if not relative.is_absolute() and ".." not in relative.parts and str(relative) not in (".", ""):
                named.add(str(relative))
    return named


def forcing(path: str, detection: sd_lib.Detection, root: pathlib.Path, named: set[str]) -> bool:
    """Whether a change to `path` changes what the check is, so only the full check may answer."""
    if path == sd_lib.LOCAL_FILE_NAME or BUILD_FILES.search(path) or path in named:
        return True
    origin = detection.origin
    return origin is not None and origin.resolve() == (root / path).resolve()


def decide(root: pathlib.Path, base: str | None, detection: sd_lib.Detection) -> Scope:
    """The scope for HEAD against `base`; raises `DeclarationError` for a declaration that does not parse,
    `MissingBase` for a declared repository's `base` that names no commit: unfetched, it read as a full check, silently."""
    if base is None:
        return Scope(FULL, NO_BASE)
    value = declaration(root)
    if not sd_lib.git_output(["rev-parse", "--verify", "--quiet", f"{base}^{{commit}}"], root):
        if value is None:
            return Scope(FULL, "no check_scope declaration")
        raise MissingBase(f"--base {base} names no commit here; fetch it, or name a base that exists")
    fork = sd_lib.git_output(["merge-base", base, "HEAD"], root)
    if not fork:
        return Scope(FULL, f"no merge base with {base}")
    if value is None:  # the fork still goes to the check as FORK_VARIABLE (sd:11313)
        return Scope(FULL, "no check_scope declaration", fork)
    paths = range_paths(root, fork)
    if not paths:
        return Scope(FULL, "no changed path to scope", fork)
    patterns, command, tools = value
    named = named_files([*detection.commands.values(), command])
    docs = matcher(patterns)
    for path in paths:
        if forcing(path, detection, root, named):
            return Scope(FULL, f"{path} decides what the check runs", fork, paths=tuple(paths))
        if not docs.fullmatch(path):
            return Scope(FULL, f"{path} is not a docs path", fork, paths=tuple(paths))
    return Scope(DOCS_ONLY, f"all {len(paths)} changed paths are docs paths", fork, tuple(command), tuple(paths),
                 None if tools is None else tuple(tools))
