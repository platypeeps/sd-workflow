"""Build run judging: a builder's report and its denied calls, the worktree's kept files, and the
words of a review round's changed lines and statements.

Part of `build_run`, split by verb (pack sd:11310); it imports no other `build_run_*` module.
"""

from __future__ import annotations

import fnmatch
import glob
import json
import os
import re
import subprocess
from collections.abc import Collection, Iterable
from pathlib import Path, PurePosixPath
from typing import Any

from . import draft, sessions
from .database import transaction
from .ship import this_host

#: A read (`git status`, `lane list`) that takes longer is unread.
READ_SECONDS = 120
# Ignored folders that `git worktree remove` may delete: tools rebuild them (pack sd:6979).
DISPOSABLE = frozenset({"__pycache__", ".ruff_cache", ".mypy_cache", ".pytest_cache"})
#: Ignored build output, by folder name, and the manifest beside it that rebuilds it: the names repo-sync's
#: `hyg_not_build` in the system repo drops. With no manifest there, the folder is data and keeps the worktree.
BUILD_OUTPUT = {"node_modules": "package.json", "target": "Cargo.toml"}
#: `bin/sd-review`'s markers of a rate-limited reply, one vocabulary: a test pins this copy to that one.
RATE_LIMIT_MARKERS = (
    "rate limit",
    "rate-limit",
    "rate_limit",
    "usage limit",
    "quota exceeded",
    "too many requests",
    "http 429",
    "status 429",
    " 429 ",
    "resource_exhausted",
)
#: How the stream reports a Bash command the system repo's `checkout_guard` could not read: it refused the
#: command's form, not a write, and tells the caller to split it. Its lane-checkout refusal reads otherwise.
GUARD_UNREAD = "PreToolUse:Bash hook error: checkout_guard cannot read this command: "


class Unread(Exception):
    """A read gave no answer: an unknown result, never a negative one."""


class Unlisted(Unread):
    """GitHub did not list the open pull requests, so whether the branch is stacked is unknown (sd:15024)."""


def judge(lines: list[str], *, session: str | None = None) -> dict:
    """The builder's verdict from the stream-json lines one child wrote: its result line, never the exit code.

    The result line must be the last but for system and command_lifecycle lines after it.
    `state` is `pass`, `denied` (with `tools`), `max_turns`,
    `rate_limited`, `failed` or `unknown`. A pass needs a `result` line of subtype `success`, `is_error`
    false and an empty `permission_denials` list, in the session the run
    recorded (`session`), else the one its `init` line named: a line of
    another session is no evidence for this run. A run that stopped at `end_turn` also passes, with `calls`,
    when each denial is a command `checkout_guard` could not read (sd:15482).
    """
    text = [line for line in lines if line.strip()]
    # Claude Code and its plugins may write system or command_lifecycle lines after the result (sd:14593).
    wrote = bool(text)
    while text and _trailer(text[-1]):
        text.pop()
    init = None
    for line in text:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("type") == "system" and record.get("subtype") == "init":
            init = record.get("session_id")
            break
    if not text:
        return {"state": "unknown", "why": f"the builder wrote no {'result' if wrote else 'stream'} line"}
    try:
        final = json.loads(text[-1])
    except ValueError:
        return {"state": "unknown", "why": "the last line before its system lines is not JSON"}
    if not isinstance(final, dict) or final.get("type") != "result":
        return {"state": "unknown", "why": "the last line before its system lines is not a result"}
    want, named = session or init, final.get("session_id")
    if not named or (want and named != want):
        return {"state": "unknown", "why": f"the result names session {named or 'none'}, not {want or 'none'}",
                "final": final}
    result = {"final": final, "session_id": named}
    denials = final.get("permission_denials")
    if not isinstance(denials, list):
        return {**result, "state": "unknown", "why": "the result has no permission_denials list"}
    if denials:
        result["calls"] = "; ".join(_denied_call(row) for row in denials)
        ended = (final.get("subtype"), final.get("is_error"), final.get("stop_reason")) == ("success", False, "end_turn")
        if not (ended and _all_unread(denials, text)):
            tools = sorted({str(row.get("tool_name") if isinstance(row, dict) else row) for row in denials})
            return {**result, "state": "denied", "tools": tools, "why": f"permission denied: {', '.join(tools)}"}
    if final.get("subtype") == "error_max_turns":
        return {**result, "state": "max_turns", "why": "the builder hit its turn limit"}
    # `sd-review`'s rule for Claude's envelope (pack sd:9907): an error with status 429, or a marker in its text.
    status, reply = final.get("api_error_status"), final.get("result")
    said = reply if isinstance(reply, str) else ""
    if final.get("is_error") is True and (type(status) is int and status == 429
                                          or any(marker in said.lower() for marker in RATE_LIMIT_MARKERS)):
        return {**result, "state": "rate_limited", "why": f"the builder's account is rate limited: {said[:300]}"}
    if final.get("subtype") != "success" or final.get("is_error") is not False:
        return {**result, "state": "failed", "why": f"the result is {final.get('subtype')}, is_error "
                                                    f"{final.get('is_error')}"}
    return {**result, "state": "pass", "why": ""}


def judge_reader(lines: list[str], *, session: str | None = None) -> dict:
    """`judge` for a child that holds `draft.TOOLS` only: a refused read voids no reply that ended in success
    (sd:12173)."""
    verdict = judge(lines, session=session)
    final = verdict.get("final")
    if (verdict["state"] == "denied" and set(verdict["tools"]) <= set(draft.TOOLS) and isinstance(final, dict)
            and final.get("subtype") == "success" and final.get("is_error") is False):
        verdict["state"] = "pass"
    return verdict


def _all_unread(denials: list, lines: list[str]) -> bool:
    """True when the stream shows each denial as a Bash call `checkout_guard` could not read, matched by its id."""
    unread = set()
    for line in lines:
        if GUARD_UNREAD not in line:
            continue
        try:
            content = json.loads(line)["message"]["content"]
        except (ValueError, KeyError, TypeError):
            continue
        for block in content if isinstance(content, list) else []:
            if (isinstance(block, dict) and block.get("type") == "tool_result" and block.get("is_error") is True
                    and str(block.get("content")).startswith(GUARD_UNREAD)):
                unread.add(str(block.get("tool_use_id")))
    return all(isinstance(row, dict) and row.get("tool_name") == "Bash" and isinstance(row.get("tool_use_id"), str)
               and row["tool_use_id"] in unread for row in denials)


def _trailer(line: str) -> bool:
    """A line that may follow the result: a JSON object whose type is exactly system or command_lifecycle."""
    try:
        record = json.loads(line)
    except ValueError:
        return False
    return isinstance(record, dict) and record.get("type") in ("system", "command_lifecycle")


def _denied_call(row) -> str:
    """One denial as the retry's brief names it: the tool and its command or path."""
    if not isinstance(row, dict):
        return str(row)
    given = row.get("tool_input")
    given = given if isinstance(given, dict) else {}
    what = given.get("command") or given.get("file_path") or given.get("path")
    return f"{row.get('tool_name')} `{str(what)[:300]}`" if what else str(row.get("tool_name"))


def _read(argv: list[str], *, env: dict | None = None, ok: Collection[int] = (0,)) -> str:
    """A short read-only command's stdout; `Unread` when it fails (an exit status not in `ok`), gives
    undecodable output or no answer in `READ_SECONDS`."""
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=READ_SECONDS, check=False,
                              stdin=subprocess.DEVNULL, env=env)
    except (OSError, subprocess.SubprocessError, UnicodeError) as error:  # bytes in no locale encoding: no answer
        raise Unread(f"{argv[0]} gave no answer: {error}") from None
    if done.returncode not in ok:
        raise Unread(f"{' '.join(argv[:4])} failed: exit {done.returncode}: {done.stderr.strip()[:200]}")
    return done.stdout


# How far, and over how many lines naming one function, `called_from` walks back toward the changed code;
# past either bound a blocker holds. ponytail: a name-based walk, no call graph; a language-aware one if it misses.
CALL_DEPTH, CALL_HITS = 6, 200


def _grep(argv: list[str], *, env: dict | None = None) -> str:
    """`_read` for `git grep`, whose exit 1 with no output means no match: "" then (pack sd:9769)."""
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=READ_SECONDS, check=False,
                              stdin=subprocess.DEVNULL, env=env)
    except (OSError, subprocess.SubprocessError, UnicodeError) as error:
        raise Unread(f"{argv[0]} gave no answer: {error}") from None
    if done.returncode == 1 and not done.stdout and not done.stderr:
        return ""
    if done.returncode != 0:
        raise Unread(f"{' '.join(argv[:4])} failed: exit {done.returncode}: {done.stderr.strip()[:200]}")
    return done.stdout


def _read_bytes(argv: list[str], *, env: dict | None = None) -> bytes:
    """`_read` for output in no known encoding: its stdout as bytes, `Unread` the same way."""
    try:
        done = subprocess.run(argv, capture_output=True, timeout=READ_SECONDS, check=False, stdin=subprocess.DEVNULL,
                              env=env)
    except (OSError, subprocess.SubprocessError) as error:
        raise Unread(f"{argv[0]} gave no answer: {error}") from None
    if done.returncode != 0:
        said = done.stderr.decode("utf-8", "replace").strip()[:200]
        raise Unread(f"{' '.join(argv[:4])} failed: exit {done.returncode}: {said}")
    return done.stdout


def kept_files(git: Collection[str], work: str, *, env: dict | None = None,
               generated: Collection[str] = (), build_output: bool = False) -> str:
    """The status lines of `work` that `git worktree remove` would lose: changes, untracked and ignored
    files, those config hides too, less the ignored ones under a `DISPOSABLE` folder; "" when it may go.

    `generated` (sd:10752) is the paths the repository declares its tools write: an ignored file one names
    is no kept line. This only reads. `git worktree remove` is the one delete, so a declared file goes with
    its tree or not at all: a tree git refuses (locked, a submodule) or a later check keeps loses nothing.
    A folder git lists whole, a nested repository, is declared only under a declared folder (sd:15821).

    With `build_output`, the sweep's read alone (sd:10830): also less a `BUILD_OUTPUT` folder beside its
    manifest. Every other caller keeps the plain read, where such a folder is still a file the run holds.
    """
    # `-z`: without it git quotes a name with a space, and no quoted name reads as declared (sd:16738).
    # Bytes, as a text-mode read turns "\r\n" in a name into "\n", and a pattern may declare that other name.
    status = _read_bytes([*git, "-C", work, "status", "--porcelain", "-z", "--ignored", "--untracked-files=all"],
                         env=env)
    try:
        entries = status.decode().split("\0")
    except UnicodeDecodeError as error:
        raise Unread(f"the status of {work} did not decode: {error}") from None
    def rebuilt(line: str) -> bool:
        # Folder parts only: git ends an ignored folder with "/", so a file of that name is no cache.
        parts = line[3:].split("/")[:-1]
        return any(part in DISPOSABLE or (build_output and part in BUILD_OUTPUT
                                          and Path(work, *parts[:at], BUILD_OUTPUT[part]).is_file())
                   for at, part in enumerate(parts))
    # A control character in a name is escaped after the match: callers read one line a file, and put it in a note.
    return "\n".join(re.sub(r"[\x00-\x1f\x7f]", lambda found: f"\\x{ord(found[0]):02x}", line)
                     for line in entries if line and not (
                         line.startswith("!! ") and (rebuilt(line) or _declared(line[3:], generated))))


#: What a worktree's folder is named while it is being removed: beside it, so the move is one rename.
ASIDE = ".sd-removing"


def put_back(git: Collection[str], repo: str, work: str, *, env: dict | None = None) -> None:
    """Have the worktree at `work` both on disk and in git's record, whichever a removal left elsewhere.

    A removal moves the tree to `work + ASIDE`, and a move is two writes: the folder's rename, and git's
    record of where the tree is. A killed `git worktree move`, or a killed run of this, leaves them at any
    of four pairs, so neither is read from the other: the folder is renamed back when it is aside, and
    `git worktree repair` then sets the record from the folder, a no-op when it is right already.
    Each step is safe to repeat, so a pass killed anywhere here is finished by the next one.
    `Unread` when either fails: the tree stays where it is, and the next pass asks again.
    """
    aside = work + ASIDE
    if Path(aside, ".git").is_file() and not os.path.lexists(work):
        try:
            os.rename(aside, work)
        except OSError as error:
            raise Unread(f"{aside} could not be moved back: {error}") from None
    if Path(work, ".git").is_file():  # a worktree, not a clone: its record may still name the aside path
        _read([*git, "-C", repo, "worktree", "repair", work], env=env)


def holds_on(connection, work: str, *, exclude: tuple[str, ...] = ()) -> str:
    """Why a session keeps `work`, by either name the tree goes by: `work`, or `work + ASIDE` while it is
    being removed; "" when none does. A beat names the path its hook found, which a move can outdate."""
    return sessions.describe([*sessions.holders(connection, work, machine=this_host(), exclude=exclude),
                              *sessions.holders(connection, work + ASIDE, machine=this_host(), exclude=exclude)])


def remove_unheld(connection, git: Collection[str], repo: str, work: str, *, exclude: tuple[str, ...] = (),
                  generated: Collection[str] = (), build_output: bool = False, env: dict | None = None) -> str:
    """`git worktree remove` `work` unless a session holds it or it is not clean: "" when removed, else why not.

    The hold check and the delete are one step only under a lock, and no lock lasts a slow delete: a hub
    closes a satellite's transaction silent for `serve.IDLE_TIMEOUT`. So the lock covers a rename alone:

    1. In one write transaction the hold is read and `git worktree move` renames the tree to `work + ASIDE`.
       A session registers a tree with a write (`sessions.beat`) and finds it by its `.git` file
       (`sessions.worktree_of`): a beat before the move is seen, one after it finds no tree at `work`.
       The commit must succeed: a lost lock proves no hold, so the tree is put back and the error raised.
    2. Aside, the hold, under both names, and `kept_files` are read again: a file or a session that reached
       the tree while the caller's checks ran is seen now, as is a beat whose hook found the tree at `work`
       before the move and committed after it. Either puts the tree back.
    3. `git worktree remove` deletes it. A refusal puts the tree back and raises `Unread`.

    A crash after 1 leaves the tree aside; `put_back` restores it on the next pass. A path already at
    `work + ASIDE` keeps the tree: git would move it inside. git refuses to move a
    locked tree or one with a submodule, as it refuses to remove one: `Unread`, and nothing moved.
    """
    aside = work + ASIDE
    if os.path.lexists(aside):  # git would move the tree into it, under its own name, where none looks
        return f"{aside} is in the way"
    try:
        with transaction(connection):
            holds = holds_on(connection, work, exclude=exclude)
            if holds:
                return holds
            _read([*git, "-C", repo, "worktree", "move", work, aside], env=env)
        # ponytail: a beat whose hook found `work` before the move but commits only after this read is
        # missed; closing that needs a lock over the delete, which no hub transaction lasts.
        holds = holds_on(connection, work, exclude=exclude)
        dirty = holds or kept_files(git, aside, env=env, generated=generated,
                                     build_output=build_output).split("\n")[0]
        if not dirty:
            _read([*git, "-C", repo, "worktree", "remove", aside], env=env)
        return dirty
    finally:  # whatever moved, even by a move that failed after its rename; a removed tree leaves none
        put_back(git, repo, work, env=env)


def _declared(path: str, patterns: Collection[str]) -> bool:
    """Whether `path`, as git names it from the root, is one `patterns` declares (`repos.generated_problems`):
    name by name, so `*` never crosses a `/`; a pattern ending in `/` takes every path under that folder.
    A `path` ending in `/` is a folder git lists whole: only a pattern ending in `/` takes one (sd:15821)."""
    names = path.split("/")
    for pattern in patterns:
        if path.endswith("/") and not pattern.endswith("/"):
            continue
        wanted = pattern.removesuffix("/").split("/")
        if (len(names) > len(wanted) if pattern.endswith("/") else len(names) == len(wanted)) and all(
                fnmatch.fnmatchcase(name, want) for name, want in zip(names[:len(wanted)], wanted, strict=True)):
            return True
    return False


def ruleable(row: dict) -> bool:
    """A blocker a ruling may clear: a review finding at a repository path. A gate line ("-") or the review
    gate's own blocker (`<review-response>`: omitted evidence; `<unknown>`) names no code a ruling judged."""
    path = row.get("path")
    return row.get("line") != "-" and isinstance(path, str) and bool(path) and not path.startswith("<")


#: The key `blocked_round` keeps a carried blocker's row of the verified report under, in the round file (sd:16865).
CARRIED_ROW = "carried_row"


def finding_words(row: dict) -> str:
    """A finding's own words, its evidence among them: each field but its place and the row it was carried from."""
    return " ".join(str(value) for key, value in row.items() if key not in ("path", "line", "instances", CARRIED_ROW))


def names_in(words: str, paths: Collection[str]) -> list[str]:
    """Each of `paths` the words name, whole, as a path-like word (`./x`, `a/../x`, absolute) or its file
    name; a file name shared with another path names both, more, never less. A name with a space or other
    character no word holds (`bin/my tool`) is found literally and whole."""
    spelled = {os.path.normpath(word.rstrip(".")) for word in re.findall(r"[\w./-]+", words) if word.rstrip(".")}
    spelled |= {os.path.basename(word) for word in spelled}
    return sorted(path for path in paths if any(
        name in spelled or re.search(r"[^\w./-]", name)
        and re.search(rf"(?<![\w.-]){re.escape(name)}(?![\w/-]|\.\w)", words)
        for name in {path, os.path.basename(path)} if name))


def changed_lines(git: Collection[str], work: str, base: str, head: str, *,
                  env: dict | None = None) -> dict[str, set[int]] | None:
    """Each path `base..head` changes, with the new-side lines its hunks touch, or no lines for a change git
    gives no range (a binary file) or whose mode changes, which stands for the whole file; None when git
    cannot answer.

    A hunk that only deletes names the lines on both sides of where the deletion now sits; a deleted file
    keeps its old path and old lines (pack sd:9769). `---`/`+++` are headers only before a file's first hunk.
    Non-ASCII paths read as themselves; a path git still quotes (a quote, a control character) makes the
    delta unknown.
    """
    try:
        diff = _read([*git, "-C", work, "-c", "core.quotePath=false", "diff", "-U0", "--no-renames", "--no-color",
                      "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/", base, head],
                     env=env)  # git's own lines and prefixes, whatever the operator's diff config says
    except Unread:
        return None
    changed: dict[str, set[int]] = {}
    path = gone = None
    named = ""
    header = deleted = False
    whole: set[str] = set()  # a mode change alters the whole file, whatever hunks it also has
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            header, path, rest = True, None, line[len("diff --git "):]
            half = (len(rest) - 5) // 2  # `a/P b/P`: renames are off, so both sides name one path
            if not (rest.startswith("a/") and rest[2 + half:] == f" b/{rest[2:2 + half]}"):
                return None  # a quoted or unparseable path: the delta is unknown
            named = rest[2:2 + half]
            changed.setdefault(named, set())  # no hunk (mode, binary): the whole file changed
        elif header and line.startswith(("old mode ", "new mode ")):
            whole.add(named)
        elif header and line.startswith(('--- "', '+++ "')):
            return None
        elif header and line.startswith("--- "):
            gone = line[6:].removesuffix("\t") if line.startswith("--- a/") else None  # git's tab after a space
        elif header and line.startswith("+++ "):
            deleted = line == "+++ /dev/null"
            path = gone if deleted else line[6:].removesuffix("\t") if line.startswith("+++ b/") else None
            if path is not None:
                changed.setdefault(path, set())
        elif line.startswith("@@") and path is not None:
            header = False
            hunk = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
            if hunk:
                at, size = (hunk[1], hunk[2]) if deleted else (hunk[3], hunk[4])
                start, count = int(at), int(size if size is not None else 1)
                changed[path].update(range(max(start, 1), start + max(count, 1) + (count == 0)))
    for name in whole:
        changed[name] = set()
    return changed if changed or not diff.strip() else None  # output naming no file is unknown, not empty


def function_words(git: Collection[str], work: str, base: str, head: str, *,
                   env: dict | None = None) -> tuple[set[str], set[str]] | None:
    """Every identifier in the functions `base..head` changes, each read whole (`--function-context`), and the
    names those lines define, so a finding naming the changed caller, or what it calls, ties to the branch
    (pack sd:9769); None when git cannot answer. A function git cannot bound widens to more lines, never fewer.

    None too for a change outside any function, a hunk that defines no name or a file with no hunk (a config
    value, a module constant, a binary, a mode): a consumer it breaks gives its finding nothing to name.
    ponytail: a language `defined_names` misses (C) holds every blocker; a per-language reader if that costs."""
    try:
        diff = _read([*git, "-C", work, "diff", "-U0", "--function-context", "--no-renames", "--no-color",
                      "--no-ext-diff", "--no-textconv", base, head], env=env)
    except Unread:
        return None
    for section in re.split(r"^diff --git .*$", diff, flags=re.M)[1:]:
        hunks = re.split(r"^@@.*$", section, flags=re.M)[1:]
        if not hunks or any(not any(defined_names(line[1:]) for line in hunk.splitlines() if line[:1] in "+- ")
                            for hunk in hunks):
            return None
    lines = [line for line in diff.splitlines() if line[:1] in "+- " and not line.startswith(("+++", "---"))]
    # Every name on a changed line, and each name a context line defines (`defined_names`).
    defined = {name for line in lines for name in (re.findall(r"[A-Za-z_]\w*", line[1:]) if line[0] in "+-"
                                                   else defined_names(line[1:]))}
    # A quoted literal reads as `"text"`, which no identifier spells: a key an exporter writes ties it to the
    # unchanged importer that reads the same key, a format and no name (sd:10027).
    return set(re.findall(r"[A-Za-z_]\w*", diff)) | literals("\n".join(line[1:] for line in lines)), defined


def literals(text: str) -> set[str]:
    """Each quoted literal of two or more characters in `text`, as `"text"` whatever its quotes (sd:10027).
    ponytail: an apostrophe in prose pairs with the next, so it reads more literals, never fewer."""
    return {f'"{body}"' for _quote, body in re.findall(r"""(["'])((?:(?!\1)[^\\\n]){2,})\1""", text)}


# Decorators that wrap a function and leave it reached by its own name; any other may file it in a table
# (`@register("a")`, `@app.route`) its readers reach by no name, an edge the name walk misses (sd:10027).
WRAPPERS = frozenset({"property", "setter", "getter", "deleter", "staticmethod", "classmethod", "abstractmethod",
                      "cached_property", "cache", "lru_cache", "wraps", "override", "final", "dataclass",
                      "contextmanager", "asynccontextmanager", "total_ordering"})
# What a test decorator files, only a test runner reads, and the gate runs those.
TEST_DECORATORS = frozenset({"mock", "unittest", "pytest"})
# Dunders reached by name through their class (`Table()` reads the class body); any other is called by syntax:
# `table[key]`, `a == b`, `obj.missing` (sd:10027).
NAMED_DUNDERS = frozenset({"__init__", "__new__", "__post_init__"})


def definition(lines: list[str], line: int) -> tuple[int, int] | None:
    """The `(start, end)` indexes of the nearest definition whose lines hold the 1-based `line`: a line below
    a function's end is not its own; None outside every function."""
    for start in range(min(line, len(lines)) - 1, -1, -1):
        if defined_names(lines[start]):
            depth = len(lines[start]) - len(lines[start].lstrip())
            # A line that opens with `)` or `]` closes a bracket (a signature split over lines), not the
            # function. ponytail: a multiline string's column-0 text still ends it; a parser if that costs.
            end = next((index for index in range(start + 1, len(lines)) if lines[index].strip()
                        and not lines[index].lstrip().startswith((")", "]"))
                        and len(lines[index]) - len(lines[index].lstrip()) <= depth), len(lines))
            if line <= end:
                return start, end
    return None


def implicit(lines: list[str], start: int, *, named: Collection[str] = ()) -> bool:
    """Whether the definition at `lines[start]` is reached by no name: a dunder outside `named`, or one under
    a decorator not in `WRAPPERS` (sd:10027). Decorator lines sit above it at its indent; a decorator's
    arguments split over lines sit deeper or close with `)`."""
    if any(name.startswith("__") and name.endswith("__") and name not in named for name in defined_names(lines[start])):
        return True
    depth = len(lines[start]) - len(lines[start].lstrip())
    for text in reversed(lines[:start]):
        indent = len(text) - len(text.lstrip())
        if not text.strip() or indent < depth:
            return False
        if indent > depth or text.lstrip().startswith((")", "]")):
            continue
        if not text.lstrip().startswith("@"):
            return False
        parts = re.findall(r"[A-Za-z_]\w*", re.split(r"[^\w.]", text.lstrip()[1:].lstrip(), maxsplit=1)[0])
        if parts and parts[-1] not in WRAPPERS and parts[0] not in TEST_DECORATORS:
            return True
    return False


def unwalked(work: Path, paths: Collection[str], *, data: Collection[str] = ()) -> list[str]:
    """Each of `paths` the name walk does not read: anything but Python source, a `.py` file or a regular file
    under `work` whose first line is a Python shebang (class pass 7 on sd:10286), and any path a `data` glob
    matches, the repository's declared runtime data (policy `runtime_data`, sd:10906), Python or not. Code
    reads such a file as data, by no name, so a round's change there reaches a blocker no edge finds. A closed
    test, not a list of configuration kinds: a symlink, a missing file or one that does not read is none, fail
    closed. Globs read as `check_scope`'s do: `*` within one segment, `**` across them."""
    declared = [re.compile(glob.translate(pattern, recursive=True, include_hidden=True)) for pattern in data]

    def python(path: str) -> bool:
        if not path or (work / path).is_symlink():
            return False
        if PurePosixPath(path).suffix == ".py":
            return True
        try:
            with open(work / path, "rb") as file:
                first = file.readline(200)
        except OSError:
            return False
        return first.startswith(b"#!") and b"python" in first
    return [f"{path} (declared runtime data)" if any(pattern.match(path) for pattern in declared)
            else f"{path} (no Python source)" for path in sorted(paths)
            if any(pattern.match(path) for pattern in declared) or not python(path)]


def round_words(git: Collection[str], work: str, base: str, head: str, *,
                env: dict | None = None) -> tuple[set[str], set[str]] | None:
    """What a ruling round's commits `base..head` changed, for `Supervisor.reaches` (sd:10286): every
    identifier in the functions they change, each read whole, and the names those changes define: each
    function changed, and each name a changed line binds at module level. None when git cannot answer.
    Unlike `function_words`, a change outside any function reads too: its names are what it binds."""
    try:
        diff = _read([*git, "-C", work, "diff", "-U0", "--function-context", "--no-renames", "--no-color",
                      "--no-ext-diff", "--no-textconv", base, head], env=env)
    except Unread:
        return None
    lines = [line for line in diff.splitlines() if line[:1] in "+- " and not line.startswith(("+++", "---"))]
    defined = {name for line in lines for name in defined_names(line[1:])}
    # A changed line binds what its whole statement binds: `TABLE = {` over lines, its entry changed. Each
    # side of each hunk is read as text, its context included (`--function-context`), so the statement's
    # first line is there.
    for hunk in re.split(r"^(?:@@|diff --git ).*$", diff, flags=re.M)[1:]:
        rows = [line for line in hunk.splitlines() if line and line[0] in "+- " and not line.startswith(("+++", "---"))]
        for side in "+-":
            text = [line[1:] for line in rows if line[0] in (" ", side)]
            marks = [index for index, line in enumerate(line for line in rows if line[0] in (" ", side))
                     if line[0] == side]
            for index in marks:
                first = statement(text, index)[0]
                # Still indented: the hunk holds no first line for it. Inside a definition the hunk shows,
                # it binds nothing at module level; else what it binds is unknown, and reaches all.
                if first.strip() and first[:1].isspace() and not any(map(defined_names, text[:index + 1])):
                    return None
                defined |= set() if first[:1].isspace() else bound_names(first)
    return {name for line in lines for name in re.findall(r"[A-Za-z_]\w*", line[1:])}, defined


def defined_names(line: str) -> set[str]:
    """The names one source line defines, in any common form (pack sd:9769): a keyword (`def`, `function`,
    `fn`, `func`, `class`, `sub`, ...), a declaration or build (`const x =`, `x := func`, `x = lambda`,
    `x = (a) =>`), a shell `x() {` or a method `x(a) {`. A form it misses still counts when its line
    changed: `function_words` takes every name on a changed line.
    ponytail: a changed line's comment words count too, so prose holds more blockers, never fewer."""
    keyword = r"\b(?:def|function|func|fn|class|sub|proc|struct|interface|type|module|trait|enum)\s+\*?\s*([A-Za-z_]\w*)"
    assigned = r"\b([A-Za-z_]\w*)\s*(?::=|=(?!=)|:)\s*(?:async\s+)?(?:function\b|func\b|lambda\b|fn\b|\([^()]*\)\s*=>|[A-Za-z_]\w*\s*=>)"
    method = r"^\s*(?:(?:async|static|public|private|protected|export|def)\s+)*([A-Za-z_]\w*)\s*\([^()]*\)\s*\{"
    return {name for pattern in (keyword, assigned, method) for name in re.findall(pattern, line)}


def _has_text(path: Path) -> bool:
    """Whether `path` holds a report: more than whitespace, or a file that exists but does not read (no
    permission, not UTF-8), which the caller must not skip for an older one (lane review of build/sd-1726)."""
    try:
        return bool(path.read_text(encoding="utf-8").strip())
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True


def instance_files(instances: Any) -> list[str]:
    """The file of each `path:line` in a finding's `instances`, as `sd-review` reads it; a value not a list
    names none (pack sd:9769)."""
    return [re.sub(r":[0-9]+$", "", entry.strip()) for entry in (instances if isinstance(instances, list) else [])
            if isinstance(entry, str) and entry.strip()]


def aliases(text: str) -> set[tuple[str, str]]:
    """Each `(name, alias)` a line binds: `parse as decode` (an import, a `use`) or `decode = parse`.
    ponytail: by line, so prose (`such as x`) binds more names, never fewer; no destructuring."""
    return (set(re.findall(r"\b([A-Za-z_]\w*)\s+as\s+([A-Za-z_]\w*)", text))
            | {(name, alias) for alias, name in re.findall(r"\b([A-Za-z_]\w*)\s*:?=\s*([A-Za-z_]\w*)\s*;?\s*$", text)})


def bound_names(line: str) -> set[str]:
    """The names a build at the start of `line` binds: `x = ...`, `a, b = ...`, `x: T = ...`,
    `const x = ...`, `x := ...`, or the name a statement mutates: `x[k] = ...`, `x.update(...)` (pack
    sd:9769). ponytail: any `x.` or `x[` start counts, so a read (`x.get(k)`) binds more, never fewer."""
    found = re.match(r"\s*(?:export\s+)?(?:(?:const|let|var)\s+)?([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)"
                     r"\s*(?::[^=]*)?:?=(?!=)", line)
    if found:
        return set(re.findall(r"[A-Za-z_]\w*", found[1]))
    # A statement that mutates a name binds what it adds: `HANDLERS["a"] = h`, `HANDLERS.update(...)`.
    mutated = re.match(r"\s*([A-Za-z_]\w*)\s*[.[]", line)
    return {mutated[1]} if mutated else set()


def statement(lines: list[str], index: int) -> list[str]:
    """The lines of the statement that holds `lines[index]`: back to the last line no bracket is open at,
    on to the line that closes the brackets left open, so a table written over lines is one statement
    (pack sd:9769), then out to the lines indentation gives it, which only widens it.
    ponytail: text at column 0 inside a string over lines still ends it; a tokenizer if that costs."""
    depths, depth = [], 0
    for text in lines:
        depths.append(depth)
        depth = max(0, depth + sum(text.count(mark) for mark in "([{") - sum(text.count(mark) for mark in ")]}"))
    depths.append(depth)
    if index >= len(lines):
        return []
    start = next(row for row in range(index, -1, -1) if depths[row] == 0)
    end = next((row for row in range(index + 1, len(depths)) if depths[row] == 0), len(lines))
    # The count reads text, so a `)` in a string or a comment ends it early, and a string or a backslash
    # over lines opens nothing: an indented line belongs to the last line above that is not indented, and
    # the statement runs on over indented lines, blank ones and closing brackets (class pass, sd:10286).
    # A comment at column 0 is no statement's first line, so the walk steps over it (sd:10806).
    if lines[start].strip() and lines[start][:1].isspace():
        start = next((row for row in range(start, -1, -1) if lines[row].strip() and not lines[row][:1].isspace()
                      and not lines[row].startswith("#")), 0)
    stop = end
    while end < len(lines) and (not lines[end].strip() or lines[end][:1].isspace()
                                or lines[end].startswith((")", "]", "}", '"""', "'''"))):
        end += 1
    while end > stop and not lines[end - 1].strip():  # the blank lines after it are not its own
        end -= 1
    return lines[start:end]


def standing_rulings(decisions: Iterable[Any]) -> list[Any]:
    """The `decision` notes of `decisions`, in id order, that still stand (sd:12644): what a builder carries out.

    One rule for every way a ruling stops standing, read as `needs_sweep.standing_ruling` reads a question's:
    a reversal or withdrawal (`needs_sweep.UNDONE`) cancels the earlier ruling of its own item that it names,
    and is no ruling itself; a later answer to the same question (`needs_sweep.RULING`) replaces the earlier
    one. A take-back that names a note of another item, a later note or none cancels nothing. Free prose is not
    parsed: `not reversing ruling #N` read as a reversal dropped N and itself (review of sd:12644), so such a
    note stands, and the brief lists each ruling's number for the builder to read it against.
    """
    from . import needs_sweep  # noqa: PLC0415
    standing: dict[tuple[int, int], Any] = {}
    answers: dict[tuple[int, int], int] = {}
    for note in sorted(decisions, key=lambda note: note["id"]):
        body = note["body"] or ""
        if undone := needs_sweep.UNDONE.match(body):
            standing.pop((note["item"], int(undone[1] or undone[2])), None)
            continue
        if not body.strip():
            continue
        if ruled := needs_sweep.RULING.match(body):
            asked = (note["item"], int(ruled[1]))
            standing.pop((note["item"], answers.get(asked, 0)), None)
            answers[asked] = note["id"]
        standing[note["item"], note["id"]] = note
    return list(standing.values())


def callable_words(text: str) -> set[str]:
    """The identifiers a finding names as code: `name(`, a snake or camel name, or a backticked dotted name."""
    words = set(re.findall(r"\b([A-Za-z_]\w*)\s*\(", text))
    words |= set(re.findall(r"\b(\w*[A-Za-z]_\w*[A-Za-z0-9]|[a-z][a-z0-9]*[A-Z]\w*)\b", text))
    for span in re.findall(r"`([^`\n]+)`", text):
        words |= set(re.findall(r"[A-Za-z_]\w*", span))
    return words  # no length floor: `go()` names a function as surely as a long name does


# Git's state for an operation a worktree has not finished; each can carry commits the tree does not show.
UNFINISHED = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "BISECT_LOG")


def unfinished(git: Collection[str], work: str, *, env: dict | None = None) -> list[str]:
    """The `UNFINISHED` names present in `work`, read where Git keeps them for that worktree (`--git-path`)."""
    argv = [*git, "-C", work, "rev-parse", *(arg for name in UNFINISHED for arg in ("--git-path", name))]
    paths = _read(argv, env=env).splitlines()
    return [name for name, path in zip(UNFINISHED, paths, strict=True) if Path(work, path).exists()]
