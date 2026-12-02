"""Machine-scope renderer for the sd-* surfaces.

The old installer targeted eighteen platforms and a repository at a time. This
one targets a machine and three platforms, and the difference in kind matters
more than the difference in size: nothing it writes lands inside a tracked
repository, so the framework has no footprint to keep in sync and nothing to
re-render after a payload edit.

Two rules constrain every write here, and both are load-bearing:

  * **It owns only names it renders or links.** `installed.json` records each
    written path with the digest of what was written, and each command link as
    `{"path", "kind": "link", "target"}` with no digest, since a link has no
    bytes of its own. `--uninstall` removes exactly those: a render whose
    digest no longer matches is refused unless forced, and a link is removed
    only while it is still a symlink resolving to its recorded target, so a
    file someone edited or a link someone retargeted by hand is never silently
    deleted. `--user` refuses to overwrite one for the same reason.
  * **It never edits a tracked repository file.** The single exception outside
    a platform home is the one SessionStart stanza in `~/.claude/settings.json`
    for `sd-handoff-restore`, which is recorded in `owned` like any other write
    and removed on uninstall.

Antigravity is deliberately not rendered. Its skill format is byte-identical to
Claude's, so the renderer would be a fourth destination and nothing more, but
which of three candidate roots `agy` actually loads is unresolved (probe P1,
R9b-D1). Rendering into the wrong one would produce surfaces that appear
installed and never load, which is worse than not rendering. The parity test
asserts the Antigravity count is zero or twelve, never partial.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path

SKILL_FILE = "SKILL.md"
STATE_DIR = "sd-ai-command-pack"
RECEIPT_NAME = "installed.json"
RECEIPT_SCHEMA = 1

# Every hook the pack registers, as data. It was three constants naming one
# hook until 2026-09-07, which was right while there was one; `skill_use` needs
# two more on two more events, and criterion 29 adds two after that. A table is
# the difference between adding a row and editing four functions.
#
# `matchers` is per event and its meaning is the event's, not ours. SessionStart
# matches a start reason. PreToolUse matches a tool name, so the pattern names
# the only two tools `bin/sd-skill-use` can act on rather than `*`: a hook that
# fires on every tool call to decide it has nothing to do is a cost paid on
# every tool call. UserPromptSubmit has nothing to match on, and the empty
# matcher is how that is spelled. `bin/sd-issue-guard` names the two tools
# that file a GitHub issue; it reads a `Bash` command before anything else and
# is silent outside a managed repository (sd:2256). `bin/sd-session-trail`
# takes the `compact` start the restore hook leaves out (sd:6023).
# `bin/sd-session-beat` keeps the session's heartbeat row: the tools that name
# a path, and the end that frees its worktrees (sd:6024). The readers are a
# group of their own, so an older install gains them with no second entry
# under the Bash group (sd:6152).
HOOK_SPECS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("bin/sd-handoff-restore", "SessionStart", ("startup", "clear")),
    ("bin/sd-session-trail", "SessionStart", ("compact",)),
    ("bin/sd-skill-use", "PreToolUse", ("Skill|Read",)),
    ("bin/sd-skill-use", "UserPromptSubmit", ("",)),
    ("bin/sd-issue-guard", "PreToolUse", ("Bash|mcp__github__issue_write",)),
    ("bin/sd-session-beat", "PreToolUse", ("Bash|Edit|Write|NotebookEdit", "Read|Grep|Glob")),
    ("bin/sd-session-beat", "SessionEnd", ("",)),
)

EXCLUDES_LINE = "CLAUDE.local.md"

#: How long a local `git` read may take here. The same bound `sd_lib` sets,
#: named separately because these four calls run before any sibling is
#: borrowed and one of them asks git what its own global config says -- a
#: question that hangs on an unreachable network filesystem like any other.
GIT_TIMEOUT = 15

#: `--pull` fetches. A network round trip is not a local read and does not
#: belong under the same number; it is still bounded, because an install that
#: waits forever for a remote is an install nobody can script.
PULL_TIMEOUT = 120



def sibling(name: str):
    """A module out of this file's own `bin/`, which is not a package.

    The installer is loaded by path as often as it is run as a script, so a
    plain `import` finds a neighbour only when the process happened to start
    in `bin/`. Reserved for the case that earns it: a rule somebody else owns.
    `sd_lib` owns the local block's markers and its grammar, and the installer
    used to keep its own copy of both -- which is why it spent its life
    writing a block the reader parsed as `{}`.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    return importlib.import_module(name)


# ------------------------------------------------------------------- location


def sandboxed(home: Path) -> bool:
    """True whenever `home` is somewhere other than the real home directory.

    Derived from the home itself rather than passed alongside it, because
    every caller that has to remember a flag is a caller that can forget one,
    and forgetting this one writes into the developer's real dotfiles.
    """
    return home != Path(os.path.expanduser("~"))


def xdg_root(var: str, home: Path, environ: dict[str, str], *parts: str) -> Path:
    """An absolute `$XDG_*_HOME`, or `home/<parts>` when there is none to use.

    `--home DIR` says "treat DIR as $HOME", but an XDG variable holds an
    absolute path into the *real* home, so honouring one under a scratch
    install sends part of that install outside the directory the caller named.

    That leak used to be patched at the entrypoint: `main()` rewrote both XDG
    roots whenever `--home` was given. Which worked, for callers that came
    through `main()`. CI found the gap on the third attempt at this class of
    bug -- `RendererParityTests` asks `platform_homes(scratch_home, os.environ)`
    where the surfaces should be, and on a runner with
    `XDG_CONFIG_HOME=/home/runner/.config` set it was told `/home/runner`,
    while the install (through `main()`, with the roots rewritten) had put them
    in the scratch home. The install stayed contained; the question about it
    did not, and the parity assertion failed against a path in the runner's
    real home. On this developer's machine both variables are unset, so both
    sides agreed and the escape was invisible.

    The fix is the one the two earlier `--home` escapes converged on: resolve
    it where it is asked rather than where it is convenient. Under a sandbox an
    override is honoured only while it stays inside the given home. Outside a
    sandbox it is honoured as set, including the unusual but legitimate case of
    an XDG root outside `$HOME` -- redirecting that would be this helper
    inventing a policy rather than closing a leak.
    """
    configured = environ.get(var, "")
    if configured and os.path.isabs(configured):
        root = Path(configured)
        if not sandboxed(home) or _is_within(root, home):
            return root
    return home.joinpath(*parts)


def _is_within(path: Path, parent: Path) -> bool:
    """Containment by path parts, not by string prefix.

    `/tmp/home-2` is not inside `/tmp/home` however much it looks like it.
    """
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def state_home(home: Path, environ: dict[str, str]) -> Path:
    """`$XDG_STATE_HOME` when usable, else `<home>/.local/state`.

    Deliberately identical in shape to `bin/sd-handoff`'s helper rather than
    imported from it: the handoff tools must work with no installer present at
    all, and a shared module would make the installer a dependency of the
    thing it installs. It differs in taking the home explicitly, because this
    one has to honour `--home` and that one has no such flag.
    """
    return xdg_root("XDG_STATE_HOME", home, environ, ".local", "state")


def config_home(home: Path, environ: dict[str, str]) -> Path:
    """`$XDG_CONFIG_HOME` when usable, else `<home>/.config`."""
    return xdg_root("XDG_CONFIG_HOME", home, environ, ".config")


def serving_tree(home: Path, environ: dict[str, str]) -> Path:
    """The dedicated clone `make setup` serves the machine from (sd:1118).

    Under the data home, so it sits outside `~/repos`, where repo-sync would
    read it as a checkout, and outside the worktree folder the lane cleans.
    """
    return xdg_root("XDG_DATA_HOME", home, environ, ".local", "share") / STATE_DIR / "serving"


def receipt_path(home: Path, environ: dict[str, str]) -> Path:
    return state_home(home, environ) / STATE_DIR / RECEIPT_NAME


@dataclass(frozen=True)
class PlatformHome:
    """Where one platform's surfaces live, and how they are named there."""

    key: str
    root: Path
    layout: str  # "directory" -> <name>/SKILL.md ; "flat" -> <name>.md

    def target_for(self, name: str) -> Path:
        if self.layout == "directory":
            return self.root / name / SKILL_FILE
        return self.root / f"{name}.md"


def platform_homes(home: Path, environ: dict[str, str]) -> list[PlatformHome]:
    """The three rendered platforms, in a stable order.

    OpenCode is flat because its command surface is one file per command; the
    P1 checklist counts them with `grep -c '^sd-'`, which only works if the
    names are the filenames.
    """
    config_root = config_home(home, environ)
    return [
        PlatformHome("claude", home / ".claude" / "skills", "directory"),
        PlatformHome("codex", home / ".codex" / "skills", "directory"),
        PlatformHome("opencode", config_root / "opencode" / "commands", "flat"),
    ]


def agent_homes(home: Path) -> list[PlatformHome]:
    """Where agents are rendered. Claude only, and that is a stated limit.

    Codex keeps its agents as TOML with the instructions embedded in a triple-
    quoted string. Producing that is a translation layer -- the exact thing
    `render` refuses to be -- and a translated agent could not be checked by the
    parity test's byte-compare, only by asserting the translation ran. So v1
    renders agents to Claude, where the format is the same file the checkout
    holds, and says plainly that Codex agents are not rendered rather than
    shipping a converter nothing verifies.
    """
    return [PlatformHome("claude", home / ".claude" / "agents", "flat")]


# -------------------------------------------------------------------- payload


@dataclass(frozen=True)
class Extra:
    """One file that ships beside a skill, and where it lands under it.

    `relative` rather than just a path because the source is not always inside
    the skill directory: a reference cited by twenty skills is stored once and
    copied into each, so the destination has to be stated separately from where
    it was read.
    """

    relative: str
    source: Path


@dataclass
class Surface:
    """One sd-* skill in the checkout, with the files it carries."""

    name: str
    skill: Path
    extras: list[Extra] = field(default_factory=list)
    #: The pack checkout it came from: an installed copy names the checkout's files by this path (sd:11300).
    checkout: Path | None = None


# A skill cites a companion file by the path it will have once installed --
# `references/source-standards.md` -- so this is what a citation looks like,
# not what a file is called.
CITATION = re.compile(r"(?<![\w/])references/([\w.-]+\.md)")
SHARED_DIR = "_shared"


def shared_references(checkout: Path) -> dict[str, Path]:
    """Companion files stored once and copied into every skill that cites them.

    Ninety citations of one file across the folded skills, and three files carry
    most of them. Storing a copy per skill would put the same paragraph in the
    repository fifty-four times, which is the exact shape ("four copies of every
    shipped script") this rebuild exists to remove. One copy in the checkout,
    fanned out at render time, keeps the skill's own relative citation working
    without making the tree the place the duplication lives.
    """

    root = checkout / "skills" / SHARED_DIR / "references"
    if not root.is_dir():
        return {}
    return {path.name: path for path in sorted(root.iterdir()) if path.is_file()}


PATHS_FILE = "paths.json"
CONTRIB_DIR = "contrib"


class PathsRefused(Exception):
    """The paths file is missing, unreadable, or does not name three paths."""


def paths_path(checkout: Path) -> Path:
    return checkout / "skills" / PATHS_FILE


def read_paths(checkout: Path) -> dict[str, dict]:
    """The three paths and the skills on each.

    Refuses rather than defaulting to disk. The whole point of requirement 10
    is that a skill installs because a path names it; an installer that fell
    back to enumerating `skills/` when the file was missing would render the
    old set and report success, which is the one failure this file exists to
    make impossible.
    """
    path = paths_path(checkout)
    if not path.is_file():
        raise PathsRefused(f"no {path}; requirement 10 says a path names what installs")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as problem:
        raise PathsRefused(f"{path} is not readable JSON: {problem}") from problem
    paths = data.get("paths")
    if not isinstance(paths, dict) or len(paths) != 3:
        found = len(paths) if isinstance(paths, dict) else 0
        raise PathsRefused(f"{path} names {found} paths; criterion 24 wants three")
    return paths


def named_skills(checkout: Path) -> set[str]:
    """Every skill any path names, as one set. A skill may be on two paths."""
    return {
        skill
        for path in read_paths(checkout).values()
        for skill in path.get("skills", [])
    }


def unnamed_directories(checkout: Path) -> list[str]:
    """Directories under `skills/` that no path names. Criterion 24's check.

    The direction matters. This answers "what is on disk that nothing names",
    which is the drift a new skill directory creates; the reverse question,
    "what is named that is not on disk", is answered by `missing_skills`. A
    check that asked only one of them would pass while the other was true.
    """
    root = checkout / "skills"
    if not root.is_dir():
        return []
    named = named_skills(checkout)
    return sorted(
        entry.name
        for entry in root.iterdir()
        if entry.is_dir() and entry.name.startswith("sd-") and entry.name not in named
    )


def missing_skills(checkout: Path) -> list[str]:
    """Skills a path names that are not under `skills/` or `contrib/`."""
    root = checkout / "skills"
    contrib = checkout / CONTRIB_DIR
    return sorted(
        name
        for name in named_skills(checkout)
        if not (root / name / SKILL_FILE).is_file()
        and not (contrib / name / SKILL_FILE).is_file()
    )


def discover_surfaces(
    checkout: Path, trials: Iterable[str] | None = None
) -> list[Surface]:
    """The union of what the paths name and what is on trial.

    Requirement 10: a skill installs because a path names it, or because it
    was used. `trials` is the second half -- the skills with an unexpired
    trial row, read from the library by the caller, because this function
    knows about files and the database is not one of its concerns.

    A trial's skill lives in `contrib/`, so both directories are searched and
    `skills/` wins when a name is in both. The order is not arbitrary: a
    promotion moves the directory from `contrib/` to `skills/` and a stale
    trial row for the promoted skill would otherwise keep rendering the copy
    that is no longer the one under review.
    """
    root = checkout / "skills"
    if not root.is_dir():
        return []
    wanted = named_skills(checkout) | set(trials or ())
    shared = shared_references(checkout)
    surfaces: list[Surface] = []
    for name in sorted(wanted):
        entry = root / name
        if not entry.is_dir():
            entry = checkout / CONTRIB_DIR / name
        if not entry.is_dir():
            continue
        skill = entry / SKILL_FILE
        if not skill.is_file():
            continue
        # Everything beside the skill, at the path it already has. Wider than
        # the `templates/*.md` this used to look for, and derived rather than
        # named: a skill that grows a `references/` or a `scripts/` directory
        # ships it without the installer needing to learn the word. `evals/`
        # is the one word it knows: `claude plugin eval` runs it from here.
        extras = [
            Extra(str(path.relative_to(entry)), path)
            for path in sorted(entry.rglob("*"))
            if path.is_file() and path != skill and path.relative_to(entry).parts[0] != "evals"
        ]
        local = {extra.relative for extra in extras}
        for cited in sorted(set(CITATION.findall(skill.read_text(encoding="utf-8")))):
            relative = f"references/{cited}"
            if relative in local or cited not in shared:
                continue
            extras.append(Extra(relative, shared[cited]))
        surfaces.append(Surface(entry.name, skill, sorted(extras, key=lambda e: e.relative), checkout))
    return surfaces


def missing_citations(surfaces: list[Surface]) -> list[str]:
    """Citations that resolve to no file, as `<skill>: <path>`.

    A skill telling the model to read `references/x.md` that was never shipped
    is broken in the way nobody notices: the instruction is followed, the read
    fails, and the run continues with whatever the model remembered instead.
    Reported by the installer rather than left to be found in a session.
    """

    problems: list[str] = []
    for surface in surfaces:
        shipped = {extra.relative for extra in surface.extras}
        text = surface.skill.read_text(encoding="utf-8")
        for name in sorted(set(CITATION.findall(text))):
            relative = f"references/{name}"
            if relative not in shipped:
                problems.append(f"{surface.name}: {relative}")
    return problems


def discover_agents(checkout: Path) -> list[Surface]:
    """Enumerate `agents/sd-*.md` from disk, for the same reason skills are.

    Agents reuse `Surface` because they are the narrower case of one: a name and
    a file, with no templates beside them. A second dataclass differing by an
    always-empty field would buy nothing.
    """
    root = checkout / "agents"
    if not root.is_dir():
        return []
    return [
        Surface(path.stem, path, checkout=checkout)
        for path in sorted(root.glob("sd-*.md"))
        if path.is_file()
    ]


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


#: Hand-placed agents a shipped `sd-*` agent replaces, with the sha256 of every
#: copy known to have been placed. No receipt ever recorded a predecessor, so
#: `prune_stale` cannot see one; this table is the only authority for removing
#: it, and a digest outside the set marks a copy somebody edited.
AGENT_PREDECESSORS: dict[str, tuple[tuple[str, frozenset[str]], ...]] = {
    "sd-slice-builder": (
        ("slice-builder", frozenset({
            "4a2788273d7ce268e6693f70bfe4883b91e6060013a6a6f185a680d5ea475799",
        })),
    ),
}


def predecessor_targets(
    agents: list[Surface], homes: list[PlatformHome]
) -> list[tuple[Path, str, frozenset[str], Surface, Path]]:
    """`(path, successor, known digests, source, render)` per predecessor on disk.

    Only a successor this checkout renders retires anything: a predecessor
    whose replacement is not shipped is still the only copy of that agent.
    `source` is the shipped successor and `render` is where it lands in the
    predecessor's home, so the caller can check it arrived.
    """
    shipped = {agent.name: agent for agent in agents}
    found = []
    for home in homes:
        for successor, predecessors in AGENT_PREDECESSORS.items():
            if successor not in shipped:
                continue
            for name, known in predecessors:
                path = home.root / f"{name}.md"
                if path.exists() or path.is_symlink():
                    found.append((path, successor, known, shipped[successor],
                                  home.target_for(successor)))
    return found


def successor_installed(source: Surface, render: Path) -> bool:
    """True when `render` is a regular file holding the shipped bytes."""
    if render.is_symlink() or not render.is_file():
        return False
    try:
        return digest(render.read_bytes()) == digest(source.skill.read_bytes())
    except OSError:
        return False


def retire_predecessors(
    agents: list[Surface], homes: list[PlatformHome], *, dry_run: bool = False
) -> tuple[list[str], list[tuple[str, str]]]:
    """Remove unmodified predecessors of shipped agents; report the rest.

    Digest-gated like `prune_stale`: a copy whose sha256 is not a known one is
    somebody's edit and stays, and so does a symlink, which points at a file
    this installer never placed. Anything else that is not a regular file
    stays unread: a FIFO would block `read_bytes` until a writer opened it.
    A removal also needs the successor on disk with the shipped bytes, so the
    gate holds whatever order a caller runs it in; a dry run skips that check,
    because it writes no successor either. Returns `(retired, skipped)` so the
    caller says what it removed and what it left behind.
    """
    retired: list[str] = []
    skipped: list[tuple[str, str]] = []
    for path, successor, known, source, render in predecessor_targets(agents, homes):
        why = f"superseded by {successor}"
        if path.is_symlink():
            skipped.append((str(path), f"a symlink; {why}"))
            continue
        if not path.is_file():
            skipped.append((str(path), f"not a regular file; {why}"))
            continue
        try:
            actual = digest(path.read_bytes())
        except OSError as exc:
            skipped.append((str(path), f"unreadable ({exc.strerror or exc}); {why}"))
            continue
        if actual not in known:
            skipped.append((str(path), f"modified; {why}"))
            continue
        if not dry_run:
            if not successor_installed(source, render):
                skipped.append((str(path), f"successor not installed; {why}"))
                continue
            try:
                path.unlink()
            except OSError as exc:
                skipped.append((str(path), f"could not remove ({exc.strerror or exc}); {why}"))
                continue
        retired.append(f"{path} ({why})")
    return retired, skipped


# -------------------------------------------------------------------- receipt


def read_receipt(path: Path) -> dict:
    """Load `installed.json`, or an empty receipt when there is none.

    A receipt that will not parse is treated as absent rather than fatal: the
    installer's job is to converge the machine on the checkout, and refusing to
    run because its own bookkeeping is corrupt would leave no way out but
    deleting the file by hand. What it must never do is *delete* on the basis
    of a receipt it could not read, and it does not -- `owned` comes back empty,
    so uninstall removes nothing it cannot account for.
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def owned_entries(receipt: dict) -> list[dict]:
    """The rows `--uninstall` and the prune steps may act on.

    A row without a `path` names nothing to remove and is dropped -- except a
    `kind: link` row, which `prune_links` reports as malformed rather than
    letting it vanish from the account without a word (C-33, review 1).
    """
    entries = receipt.get("owned")
    if not isinstance(entries, list):
        return []
    return [
        item
        for item in entries
        if isinstance(item, dict) and ("path" in item or item.get("kind") == "link")
    ]


def write_receipt(path: Path, payload: dict) -> None:
    """Write the receipt atomically, so an interrupted run leaves the old one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    scratch = path.with_name(path.name + ".tmp")
    scratch.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    os.replace(scratch, path)


# ---------------------------------------------------------------- git context


def git_context(checkout: Path) -> dict:
    """Commit, branch, and dirtiness of the serving checkout.

    Recorded for diagnosis only -- nothing refuses on it. `--pull` is the
    command that cares whether the checkout is clean and on main, and it checks
    at the moment it matters rather than trusting a field written earlier.
    """
    git = sibling("sd_lib").git_output
    return {
        "commit": git(["rev-parse", "HEAD"], checkout) or "",
        "branch": git(["rev-parse", "--abbrev-ref", "HEAD"], checkout) or "",
        "dirty": bool(git(["status", "--porcelain"], checkout)),
    }


# --------------------------------------------------------------------- render


@dataclass
class Written:
    path: Path
    sha256: str
    kind: str


class MetadataRefused(ValueError):
    """Invocation metadata cannot be translated without changing its meaning."""


def metadata_rows(data: bytes, label: str, indent: str = "") -> tuple[list[str], dict]:
    """Read plain block-mapping keys; retain other sections as opaque bytes.

    This is deliberately not YAML. Invocation controls accept lowercase booleans
    and plain keys only. Flow mappings, aliases, quoted keys, and duplicate keys
    refuse instead of acquiring a second interpretation.
    """
    try:
        lines = data.decode("utf-8").splitlines(keepends=True)
    except UnicodeError as error:
        raise MetadataRefused(f"{label}: metadata is not UTF-8") from error
    fields: dict[str, tuple[int, str]] = {}
    for index, line in enumerate(lines):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith(indent):
            raise MetadataRefused(f"{label}: unsupported indentation")
        part = line[len(indent):].rstrip("\r\n")
        if part.startswith(" "):
            if not fields:
                raise MetadataRefused(f"{label}: unsupported indentation")
            if next(reversed(fields)) in ("disable-model-invocation", "allow_implicit_invocation"):
                raise MetadataRefused(f"{label}: invocation controls cannot have scalar continuation lines")
            continue
        match = re.fullmatch(r"([a-zA-Z_][\w-]*):(?:[ \t]+(.*))?", part)
        if match is None:
            raise MetadataRefused(f"{label}: unsupported mapping syntax: {part}")
        key, value = match.group(1), match.group(2) or ""
        if key in fields:
            raise MetadataRefused(f"{label}: duplicate {key}")
        fields[key] = (index, value)
    return lines, fields


def invocation_bool(value: str, label: str) -> bool:
    match = re.fullmatch(r"(true|false)(?:[ \t]+#.*)?", value.strip())
    if match is None:
        raise MetadataRefused(f"{label}: expected plain true or false")
    return match.group(1) == "true"


def codex_policy(data: bytes, allow: bool | None) -> bytes:
    """Preserve interface/dependency bytes and insert one compatible policy."""
    lines, fields = metadata_rows(data, "agents/openai.yaml")
    entry = f"  allow_implicit_invocation: {str(allow).lower()}\n"
    if "policy" not in fields:
        if allow is None:
            return data
        separator = b"" if not data or data.endswith(b"\n") else b"\n"
        return data + separator + b"policy:\n" + entry.encode()
    start, value = fields["policy"]
    if value.split("#", 1)[0].strip():
        raise MetadataRefused("agents/openai.yaml: policy requires a block mapping")
    end = min((row[0] for row in fields.values() if row[0] > start), default=len(lines))
    _, policy = metadata_rows("".join(lines[start + 1:end]).encode(), "policy", "  ")
    if "allow_implicit_invocation" in policy:
        actual = invocation_bool(policy["allow_implicit_invocation"][1], "policy")
        if allow is not None and actual != allow:
            raise MetadataRefused("agents/openai.yaml: conflicting invocation policy")
        return data
    if allow is None:
        return data
    if not lines[start].endswith("\n"):
        lines[start] += "\n"
    lines.insert(start + 1, entry)
    return "".join(lines).encode()


def codex_payload(surface: Surface) -> tuple[bytes, dict[str, bytes], bool]:
    """Translate only the Claude command marker, never the Markdown body."""
    body = surface.skill.read_bytes()
    extras = {extra.relative: extra.source.read_bytes() for extra in surface.extras}
    if not body.startswith(b"---\n") and not body.startswith(b"---\r\n"):
        return body, extras, False
    match = re.match(br"\A---\r?\n(.*?)^---[ \t]*\r?\n", body, re.M | re.S)
    if match is None:
        raise MetadataRefused(f"{surface.name}: unterminated frontmatter")
    lines, fields = metadata_rows(match.group(1), surface.name)
    marker = fields.get("disable-model-invocation")
    if marker is None:
        if "agents/openai.yaml" in extras:
            codex_policy(extras["agents/openai.yaml"], None)
        return body, extras, False
    index, value = marker
    allow = not invocation_bool(value, surface.name)
    del lines[index]
    body = body[:match.start(1)] + "".join(lines).encode() + body[match.end(1):]
    key = "agents/openai.yaml"
    extras[key] = codex_policy(extras.get(key, b""), allow)
    return body, extras, True


#: A skill's citation of a file in the pack checkout, which an installed copy does not sit in (sd:11300):
#: "the sd-workflow checkout's `F`" or "`F` in the sd-workflow checkout", lines wrapped anywhere.
CHECKOUT_FILE = re.compile(rb"the\s+sd-workflow\s+checkout's\s+`([^`\n]+)`|`([^`\n]+)`\s+in\s+the\s+sd-workflow\s+checkout")
#: Any other mention of the checkout.
CHECKOUT_NAME = re.compile(rb"the\s+sd-workflow\s+checkout")


def localize(data: bytes, checkout: Path | None) -> bytes:
    """`data` with each citation of the pack checkout naming its path, so an installed skill's read resolves."""
    if checkout is None:
        return data
    root = os.fsencode(checkout)
    data = CHECKOUT_FILE.sub(lambda match: b"`" + root + b"/" + (match.group(1) or match.group(2)) + b"`", data)
    return CHECKOUT_NAME.sub(lambda match: b"the sd-workflow checkout (`" + root + b"`)", data)


def render_plan(surfaces: list[Surface], homes: list[PlatformHome], kind: str) -> list:
    """Validate the complete payload before creating any destination files."""
    planned = []
    for home in homes:
        for surface in surfaces:
            adapted = home.key == "codex" and kind == "skill"
            if adapted:
                body, extras, policy = codex_payload(surface)
            else:
                body = surface.skill.read_bytes()
                extras = {extra.relative: extra.source.read_bytes() for extra in surface.extras}
                policy = False
            body = localize(body, surface.checkout)
            extras = {relative: localize(data, surface.checkout) if relative.endswith(".md") else data
                      for relative, data in extras.items()}
            target = home.target_for(surface.name)
            planned.append((target, body, f"{kind}:{home.key}"))
            if home.layout == "directory":
                for relative, data in extras.items():
                    category = "invocation-policy" if policy and relative == "agents/openai.yaml" else "companion"
                    planned.append((target.parent / relative, data, f"{category}:{home.key}"))
    return planned


def atomic_policy_write(target: Path, body: bytes) -> None:
    """Never expose a partial render or truncate the previous owned version.

    Named for the Codex policies it first covered; every render uses it since
    sd:1118, so a failed install finds each previous file whole to restore.
    """
    with tempfile.TemporaryDirectory(prefix=".sd-policy-", dir=target.parent) as directory:
        scratch = Path(directory) / target.name
        scratch.write_bytes(body)
        if target.exists():
            scratch.chmod(target.stat().st_mode & 0o777)
        os.replace(scratch, target)


def write_render_plan(planned: list, dry_run: bool) -> list[Written]:
    written = []
    for target, body, kind in planned:
        written.append(Written(target, digest(body), kind))
        if not dry_run:
            target.parent.mkdir(parents=True, exist_ok=True)
            atomic_policy_write(target, body)
    return written


def render_collisions(planned: list, previous: list[dict], legacy: list[tuple[Path, str]]) -> None:
    """No render overwrites an unowned or modified file (sd:3492).

    `make setup` runs this unattended, so an overwrite would lose an edit with
    nobody watching. Owned is a receipt row, or a row of the old fleet
    installer's receipt, whose digest still matches; a file that already holds
    the planned bytes loses nothing, so a lost receipt over an unchanged
    payload still installs.
    """
    owned: dict[str, str | None] = {str(path): sha for path, sha in legacy}
    owned.update(
        (row["path"], row.get("sha256")) for row in previous if isinstance(row.get("path"), str))
    refused = []
    for target, body, _ in planned:
        if not (target.exists() or target.is_symlink()):
            continue
        if target.is_symlink() or not target.is_file():
            refused.append(f"{target}: not a regular file")
            continue
        actual = digest(target.read_bytes())
        if actual == digest(body) or owned.get(str(target)) == actual:
            continue
        why = "modified since it was installed" if str(target) in owned else "not installed by this pack"
        refused.append(f"{target}: {why}")
    if refused:
        raise MetadataRefused(
            "refusing to overwrite; move it aside or delete it, then re-run:\n  "
            + "\n  ".join(refused))


def restore_policies(backups: list, out) -> None:
    """Restore a failed install's renders only while their new bytes remain unchanged.

    Named for the Codex policies it first covered; since sd:1118 it covers
    every render, so a failed activation leaves no file of the target behind.
    """
    for target, expected, previous in backups:
        try:
            if not target.exists():
                continue
            if target.is_symlink() or not target.is_file() or target.read_bytes() != expected:
                print(f"  left in place (render changed during failed install): {target}", file=out)
                continue
            if previous is None:
                target.unlink()
            else:
                atomic_policy_write(target, previous)
        except OSError as error:
            print(f"  render recovery failed: {target}: {error}", file=out)


def render(
    surfaces: list[Surface],
    homes: list[PlatformHome],
    *,
    kind: str = "skill",
    dry_run: bool = False,
) -> list[Written]:
    """Copy payload bytes, with the checkout path in each Markdown file (`localize`) and one Codex-only
    invocation metadata adapter."""
    return write_render_plan(render_plan(surfaces, homes, kind), dry_run)


# ------------------------------------------------------- the one settings edit


def hook_specs(checkout: Path) -> list[tuple[str, str, tuple[str, ...]]]:
    """`HOOK_SPECS` with each command resolved against this checkout."""
    return [(str(checkout / command), event, matchers)
            for command, event, matchers in HOOK_SPECS]


def install_hook(settings: Path, specs, *, dry_run: bool = False) -> bool:
    """Register every spec in `specs` on its own event and matchers.

    This is the only file outside a platform home the installer ever writes,
    and it is somebody else's file: `~/.claude/settings.json` holds hooks from
    the machine's other installers. So the edit is surgical -- the settings are
    loaded, each command is added under exactly its own matchers, everything
    else is written back untouched -- and it is idempotent, because a second
    `--user` run must not leave a hook registered twice.

    One read and one write for the whole table, not one per spec. Three
    sequential read-modify-writes of a file we do not own is three chances to
    interleave with another installer doing the same.

    Returns True when the file changed.
    """
    try:
        data = json.loads(settings.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError):
        # Refuse rather than overwrite: a settings file that will not parse is
        # a file whose contents we would be destroying, not converging.
        raise SystemExit(
            f"error: {settings} exists but is not readable JSON; "
            "fix or move it, then re-run."
        ) from None
    if not isinstance(data, dict):
        raise SystemExit(f"error: {settings} is not a JSON object; fix or move it, then re-run.")

    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise SystemExit(f"error: {settings} has a non-object 'hooks' key; fix or move it, then re-run.")

    changed = False
    for command, event, matchers in specs:
        groups = hooks.setdefault(event, [])
        if not isinstance(groups, list):
            raise SystemExit(
                f"error: {settings} has a non-list '{event}' hook list; fix or move it, then re-run."
            )
        for matcher in matchers:
            group = None
            for candidate in groups:
                if isinstance(candidate, dict) and candidate.get("matcher") == matcher:
                    group = candidate
                    break
            if group is None:
                group = {"matcher": matcher, "hooks": []}
                groups.append(group)
                changed = True
            entries = group.setdefault("hooks", [])
            if not isinstance(entries, list):
                raise SystemExit(
                    f"error: {settings} {event}/{matcher} has a non-list 'hooks'; fix or move it, then re-run."
                )
            if any(
                isinstance(entry, dict) and entry.get("command") == command
                for entry in entries
            ):
                continue
            entries.append({"type": "command", "command": command})
            changed = True

    if changed and not dry_run:
        settings.parent.mkdir(parents=True, exist_ok=True)
        scratch = settings.with_name(settings.name + ".sd-tmp")
        scratch.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        os.replace(scratch, settings)
    return changed


def remove_hook(settings: Path, commands, *, dry_run: bool = False) -> bool:
    """Drop our hook entries, and any matcher group we thereby emptied.

    `commands` comes off the receipt, so an uninstall run by a newer pack
    against an older receipt removes exactly what that older run registered
    and leaves alone what it never wrote.

    Only entries whose command is one of ours are removed; another installer's
    hook under the same matcher survives, which is why a group is deleted only
    when it ends up empty.
    """
    try:
        data = json.loads(settings.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return False

    wanted = set(commands)
    ours = {
        (event, matcher)
        for command, event, matchers in HOOK_SPECS
        for matcher in matchers
        if any(held.endswith(command) for held in wanted)
    }

    changed = False
    for event in {event for event, _ in ours}:
        groups = hooks.get(event)
        if not isinstance(groups, list):
            continue
        surviving = []
        for group in groups:
            # Another installer's entry may hold any JSON; only strings can be ours.
            matcher = group.get("matcher") if isinstance(group, dict) else None
            if not isinstance(matcher, str) or (event, matcher) not in ours:
                surviving.append(group)
                continue
            entries = group.get("hooks")
            if not isinstance(entries, list):
                surviving.append(group)
                continue
            kept = [
                entry
                for entry in entries
                if not (isinstance(entry, dict) and isinstance(entry.get("command"), str)
                        and entry["command"] in wanted)
            ]
            if len(kept) != len(entries):
                changed = True
            if kept:
                group["hooks"] = kept
                surviving.append(group)
            elif not entries:
                surviving.append(group)
        if surviving:
            hooks[event] = surviving
        else:
            # Leaving `"SessionStart": []` behind would be residue of exactly
            # the kind uninstall exists to remove: an empty key in someone
            # else's file that only we ever put there.
            hooks.pop(event, None)
    if not changed:
        return False
    if not hooks:
        data.pop("hooks", None)
    if not dry_run:
        scratch = settings.with_name(settings.name + ".sd-tmp")
        scratch.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        os.replace(scratch, settings)
    return True


# ------------------------------------------------------------ global excludes


def configured_excludes() -> str | None:
    """`core.excludesFile` from the global config; `None` when git cannot answer.

    `""` says nothing is set, and invites writing the config -- `--get` exits 1
    on an unset key, so a non-zero exit is that answer, not a failure. `None`
    says a machine with no usable git, whose global config we may not guess at.
    """
    try:
        done = subprocess.run(  # nosec B603 - fixed argv, no shell
            ["git", "config", "--global", "--get", "core.excludesFile"],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else ""


def excludes_file(
    home: Path, environ: dict[str, str], *, sandboxed: bool = False
) -> Path:
    """Where git keeps the user's global excludes, honouring what is set.

    If `core.excludesFile` is already configured we use it, because writing our
    line into a different file would leave it configured and ignored. Only when
    nothing is configured do we fall back to git's own default location, and
    only then do we set the config.

    `sandboxed` is what makes `--home` mean what it says. Git's global config
    is per-user, not per-`$HOME`-argument, so consulting it under a scratch
    install would resolve to the real `~/.gitignore_global` and append a line
    to the machine's actual excludes -- an install told to stay in a temporary
    directory reaching outside it. Under a sandbox the lookup is skipped
    entirely and the path is derived from the given home.
    """
    if sandboxed:
        return config_home(home, environ) / "git" / "ignore"
    configured = configured_excludes()
    if configured:
        return Path(os.path.expanduser(configured))
    return config_home(home, environ) / "git" / "ignore"


def ensure_excludes_line(path: Path, *, dry_run: bool = False) -> bool:
    """Ensure exactly one `CLAUDE.local.md` line in the global excludes.

    One line, appended, never rewritten: this file is the user's, and every
    other line in it belongs to them. Returns True when the file changed.
    """
    try:
        existing = path.read_text(encoding="utf-8")
    except OSError:
        existing = ""
    if any(line.strip() == EXCLUDES_LINE for line in existing.splitlines()):
        return False
    if dry_run:
        return True
    path.parent.mkdir(parents=True, exist_ok=True)
    prefix = "" if not existing or existing.endswith("\n") else "\n"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"{prefix}{EXCLUDES_LINE}\n")
    return True


def set_excludes_config(
    path: Path, *, dry_run: bool = False, sandboxed: bool = False
) -> None:
    """Point `core.excludesFile` at `path` when nothing points anywhere yet.

    Never under a sandbox: the config it would write is the real user's, and a
    scratch install has no business naming a temporary directory as the
    machine's global excludes file.
    """
    if sandboxed:
        return
    if configured_excludes() != "":  # `None` is git unavailable, not "unset"
        return
    if dry_run:
        return
    try:
        subprocess.run(  # nosec B603 - fixed argv, no shell
            ["git", "config", "--global", "core.excludesFile", str(path)],
            capture_output=True,
            timeout=GIT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        # Same answer as `configured_excludes` gives for an unusable git: this
        # writes a convenience, and an install does not fail over one.
        return


# ------------------------------------------------------------------ reconcile


def prune_stale(
    previous: list[dict], current: set[str], *, dry_run: bool = False, retry: list[dict] | None = None
) -> list[tuple[str, str]]:
    """Delete renders this checkout no longer produces.

    This is what makes a renamed or retired surface actually disappear instead
    of lingering as an installed command that no longer exists in the payload.
    The receipt is the authority: a path is removed only if a previous run
    recorded writing it, and only if its digest still matches what was written,
    so a file edited by hand survives and is reported rather than deleted.

    Returns `(path, reason)` for everything skipped, so the caller can say what
    it left behind rather than leave the user to discover it. A row that failed
    on an `OSError` is also appended to `retry`, for the receipt to carry
    (sd:2927).
    """
    retry = [] if retry is None else retry
    skipped: list[tuple[str, str]] = []
    for entry in previous:
        raw = entry.get("path")
        if not isinstance(raw, str) or raw in current:
            continue
        if entry.get("kind") in ("hook", "link"):
            # A hook row is a stanza in settings.json; a link row has no digest
            # and `prune_links` owns it. Digesting through a link would read
            # the script it points at and never match.
            continue
        target = Path(raw)
        if not target.exists():
            continue
        recorded = entry.get("sha256")
        try:
            actual = digest(target.read_bytes())
        except OSError as exc:
            skipped.append((raw, f"unreadable ({exc.strerror or exc})"))
            retry.append(entry)
            continue
        if recorded != actual:
            skipped.append((raw, "modified since it was installed"))
            continue
        if not dry_run:
            try:
                target.unlink()
            except OSError as exc:
                skipped.append((raw, f"could not remove ({exc.strerror or exc})"))
                retry.append(entry)
                continue
            prune_empty_dirs(target.parent)
    return skipped


def prune_empty_dirs(start: Path) -> None:
    """Walk up removing directories we emptied, stopping at the first that is not.

    Bounded by `rmdir` refusing a non-empty directory: the loop cannot escape
    into a populated tree, because the first directory holding anything else
    ends it.
    """
    current = start
    for _ in range(3):
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


# ------------------------------------------------------------- command links


def bin_commands(checkout: Path) -> list[str]:
    """The extensionless executables in `bin/`: `sd` and the `sd-*` commands.

    Enumerated from the directory, never from a list here. The `sd_*.py` beside
    them are modules and are excluded by their suffix.
    """
    return sorted(
        entry.name
        for entry in (checkout / "bin").glob("sd*")
        if entry.suffix == "" and entry.is_file() and os.access(entry, os.X_OK)
    )


@dataclass(frozen=True)
class Link:
    """One command's link: where it goes, what it points at, what is there now."""

    name: str
    path: Path
    target: Path
    state: str  # "absent", "ours", "recorded" or "foreign"


class LinkFailed(Exception):
    """A link could not be made; whatever this run linked has been unlinked."""


def link_plan(checkout: Path, bin_dir: Path, recorded: dict[str, str] | None = None) -> list[Link]:
    """Classify `bin_dir/<name>` for every command, before anything is written.

    "Ours" is a symlink, absolute or relative, that resolves to this checkout's
    copy; it is kept as it is, inode and all. "Recorded" is a symlink still at
    the target `recorded`, the receipt's link rows, names for that path: an
    earlier install made it, `prune_links` could remove it, so this run may
    retarget it. Only the serving tree passes `recorded` (sd:3141). Anything
    else at the path -- a regular file, a dangling link, a link into another
    checkout no row names -- is foreign, and one foreign entry refuses the
    whole run. The plan runs first thing in `cmd_user`, before the library is
    opened, because `expire_trials` writes to the shared database and a
    refusal must leave nothing changed.
    """
    recorded = recorded or {}
    plans: list[Link] = []
    for name in bin_commands(checkout):
        path = bin_dir / name
        target = checkout / "bin" / name
        if not path.is_symlink() and not path.exists():
            state = "absent"
        elif path.is_symlink() and _resolves_to(path, target):
            state = "ours"
        elif path.is_symlink() and str(path) in recorded and _resolves_to(path, Path(recorded[str(path)])):
            state = "recorded"
        else:
            state = "foreign"
        plans.append(Link(name, path, target, state))
    return plans


def link_commands(plans: list[Link], bin_dir: Path, recovery: ExitStack, *, dry_run: bool = False) -> list[dict]:
    """Make the absent links and return one receipt row per command.

    A row carries the link's `path` and its `target` and no digest: a link has
    no bytes of its own, and a digest read through it would be the script's.
    An `OSError` on any link unlinks every link this call made and raises
    `LinkFailed`, so no link exists that no receipt names; `cmd_user` then
    puts the renders made before this back. A recorded link is replaced by a
    rename over it, and a failure points every link this call replaced back at
    its old target, so the old receipt still holds. `recovery` keeps that undo
    armed after this returns, for a failure later in the install; the caller
    disarms it once the receipt is written. A checkout with no commands links
    nothing and makes no directory.
    """
    rows = [
        {"path": str(plan.path), "kind": "link", "target": str(plan.target)}
        for plan in plans
    ]
    if dry_run or not plans:
        return rows
    made: list[Path] = []
    moved: list[tuple[Path, str]] = []
    recovery.callback(_undo_links, made, moved)
    for plan in plans:
        if plan.state == "ours":
            continue
        # The directory is made inside the handler with the link: an
        # unwritable parent is the same failure as an unwritable link, one
        # line and rc 1, not a traceback (C-31).
        try:
            bin_dir.mkdir(parents=True, exist_ok=True)
            if plan.state == "recorded":
                old = os.readlink(plan.path)
                _replace_link(plan.path, plan.target)
                moved.append((plan.path, old))
            else:
                os.symlink(plan.target, plan.path)
                made.append(plan.path)
        except OSError as exc:
            _undo_links(made, moved)
            raise LinkFailed(
                f"could not link {plan.path} ({exc.strerror or exc})"
            ) from exc
    return rows


def _undo_links(made: list[Path], moved: list[tuple[Path, str]]) -> None:
    """Remove the links one `link_commands` call made and point the ones it moved back; once."""
    for path in made:
        path.unlink(missing_ok=True)
    for path, old in moved:
        _replace_link(path, Path(old))
    made.clear()
    moved.clear()


def _replace_link(path: Path, target: Path) -> None:
    """Point the link at `path` to `target` in one rename, so no moment finds it missing.

    The spare link takes a name no file holds, because `os.symlink` refuses
    one that exists; so the only file this removes is the spare it made.
    """
    while True:
        spare = path.with_name(f".{path.name}.sd-install-{secrets.token_hex(8)}")
        try:
            os.symlink(target, spare)
            break
        except FileExistsError:
            continue
    try:
        os.replace(spare, path)
    except OSError:
        spare.unlink()
        raise


def prune_links(
    previous: list[dict], keep: set[str], *, dry_run: bool = False, retry: list[dict] | None = None
) -> list[tuple[str, str]]:
    """Remove every recorded link this run did not produce, if it is still ours.

    `keep` is the set of link paths this run produced -- under `--uninstall`
    it is empty, so every row is a candidate; under `--user` only a retired
    command's is. Not `cmd_user`'s `current`, which holds rendered paths and
    would retire every link on every run. A row is removed only while its
    path is still a symlink that resolves to its recorded target, the same
    test `link_plan` uses to call a link ours; a retargeted link or a regular
    file at the path is left and reported. A link the receipt never named is
    never a candidate, and the directory itself stays.

    Returns `(path, reason)` for everything left, and fills `retry`, as
    `prune_stale` does.
    """
    retry = [] if retry is None else retry
    skipped: list[tuple[str, str]] = []
    for entry in previous:
        if entry.get("kind") != "link":
            continue
        raw = entry.get("path")
        target = entry.get("target")
        if not isinstance(raw, str) or not isinstance(target, str):
            # `owned_entries` admits any dict with a `path`, and a link row
            # without one. A row this function cannot read is nothing it may
            # remove, and it says so rather than aborting the run (C-33); a
            # row with no path is shown whole, there being no path to name.
            shown = str(raw) if raw is not None else json.dumps(entry, sort_keys=True)
            skipped.append((shown, "malformed link row"))
            continue
        if raw in keep:
            continue
        path = Path(raw)
        if not path.is_symlink() and not path.exists():
            continue
        if not (path.is_symlink() and _resolves_to(path, Path(target))):
            skipped.append((raw, "not our link"))
            continue
        if not dry_run:
            try:
                path.unlink()
            except OSError as exc:
                skipped.append((raw, f"could not remove ({exc.strerror or exc})"))
                retry.append(entry)
    return skipped


# ------------------------------------------------------------- legacy receipt

LEGACY_RECEIPT = ("machine", "machine-receipt.json")
LEGACY_FAMILY_ROOTS = {
    "agents-skills": (".agents", "skills"),
    "agents-bin": (".agents", "bin"),
    "agents-docs": (".agents", "docs"),
    "gemini-commands": (".gemini", "commands"),
}


def legacy_receipt_path(home: Path, environ: dict[str, str]) -> Path:
    """Where the old fleet installer left its receipt."""
    return state_home(home, environ) / STATE_DIR / Path(*LEGACY_RECEIPT)


def legacy_targets(home: Path, environ: dict[str, str]) -> list[tuple[Path, str]]:
    """Enumerate what the old fleet installer wrote, from its own receipt.

    Enumeration comes from the receipt rather than from a list written here,
    for the reason the whole rebuild exists: a list would be a second copy of
    the truth, and the copy is what goes stale. Entries whose family we no
    longer recognise are skipped rather than guessed at.

    Returns `(path, sha256)` pairs; the digest is what lets `--adopt-legacy`
    refuse to delete a file somebody has since edited.
    """
    data = read_receipt(legacy_receipt_path(home, environ))
    rows = data.get("files")
    if not isinstance(rows, list):
        return []
    config_root = config_home(home, environ)
    roots = {
        family: home.joinpath(*parts)
        for family, parts in LEGACY_FAMILY_ROOTS.items()
    }
    roots["opencode-commands"] = config_root / "opencode" / "commands"

    found: list[tuple[Path, str]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        family = row.get("family")
        root = roots.get(family) if isinstance(family, str) else None
        relative = row.get("path")
        if root is None or not isinstance(relative, str) or not relative:
            continue
        recorded = row.get("digest", "")
        if isinstance(recorded, str) and recorded.startswith("sha256:"):
            recorded = recorded[len("sha256:") :]
        found.append((root / relative, recorded if isinstance(recorded, str) else ""))
    return found


# ------------------------------------------------------- the per-repo block

LOCAL_BLOCK_FILE = "CLAUDE.local.md"

# Taken from the reader, not retyped beside it. The installer kept its own
# lower-case pair, so `parse_local_block` found no start marker and returned
# `{}` for every block this file has ever written -- `mode`, `check`, `test`,
# `lint`, and now `reviewers`, which is consent, all unread. It stayed
# invisible because `mode`'s fallback is the value it failed to read, and
# because the reader's own tests hand-write the reader's markers rather than
# producing a block with the installer. Two hand-maintained copies of one
# format is the whole cause, so there is now one copy and `sd_lib` holds it.
BLOCK_BEGIN = sibling("sd_lib").LOCAL_BLOCK_START
BLOCK_END = sibling("sd_lib").LOCAL_BLOCK_END

#: What this installer wrote until 2026-09-06, and what a repository set up
#: before then still carries.
LEGACY_BLOCK_MARKERS = (
    ("<!-- sd-ai-command-pack:begin -->", BLOCK_BEGIN),
    ("<!-- sd-ai-command-pack:end -->", BLOCK_END),
)

#: The unmarked prose the same installer wrote into the body: two lines from
#: 43170716 (2026-08-30), three from ffb86115 (the morning of 2026-09-06),
#: verbatim. Neither is `key: value`, so the reader raised on the body and
#: `--repo` stopped before the write that would have replaced it. These lines
#: are ours, and a refresh reads past them; any other line the reader refuses
#: is the operator's, and is refused with the file left as it was, because a
#: mistyped denial dropped on the floor would widen consent.
LEGACY_BLOCK_PROSE = frozenset({
    "sd-ai-command-pack, machine-scope. Work items live under `docs/work/`; nothing",
    "else in this repo belongs to the framework.",
    "else in this repo belongs to the framework. The workflow these keys override is",
    "`WORKFLOW.md` in the pack checkout; it is the one page that states the policy.",
})

# Commented, because the body is the reader's grammar and not prose with keys
# in it: `parse_scalars` refuses a line that is neither blank, a comment, nor
# `key: value`. Unmarked, these three lines raised `ConfigError` on every read
# -- a second way the same block was unreadable, and one the marker fix alone
# would have left standing; `without_legacy_prose` is how a refresh gets past it.
#: The menu of keys, not the answers. Every key line here is written out
#: commented -- see `consent_body` -- so this is the template a reader
#: uncomments a line of, and the one place the key set is spelled.
DEFAULT_BLOCK_BODY = """\
# sd-ai-command-pack, machine-scope. Work items live under `docs/work/`; nothing
# else in this repo belongs to the framework. The workflow these keys override
# is `WORKFLOW.md` in the pack checkout; the one page that states the policy.
# Parallel work follows its "Parallel work" section: one writer per checkout, read-only fan-out, one merge lane, a budget on every worker.
# Generated HTML goes to `docs/dashboard/`, which is gitignored and which the
# local dashboard discovers; a Claude artifact is published only when asked.
#
# Every key below is written commented out, and a commented key is unset.
# Uncomment one to override this repository, and only then: `mode` resolves
# from the remote, `check`, `test` and `lint` resolve from whatever build file
# this repository actually has, and an override that repeats the resolved
# answer is a copy that goes stale the day the repository changes.

    mode: full
    check: <the command that verifies this repo, e.g. `make check`>
    test: <optional, when this repo spells its tests separately>
    lint: <optional, same>
    reviewers: <registry entries allowed to receive this repo's diff>
    guest_allow: <docs/decisions, in guest mode, to commit decision records>
"""


def migrated(text: str) -> str:
    """`text` with an unreadable block's markers rewritten to the reader's.

    In place, and not beside it. Switching the pair without this would find no
    block, append a second one, and leave the operator's answers -- the
    `reviewers` line among them -- in the copy nothing reads. Nothing else can
    do this instead: `--adopt-legacy` enumerates the old fleet installer's
    renders from its own receipt, and no receipt anywhere lists the
    repositories that have a block, so the only moment a repository's markers
    can be corrected is the next `--repo` run inside it.
    """
    for old, new in LEGACY_BLOCK_MARKERS:
        text = text.replace(old, new)
    return text


def write_local_block(
    repo: Path, *, dry_run: bool = False, consent: str | None = None
) -> str:
    """Create or refresh the marked block in the repo's `CLAUDE.local.md`.

    The file is untracked by construction -- `CLAUDE.local.md` is the one line
    the installer puts in the global excludes -- so this is not an exception to
    "never edits a tracked repo file". If it somehow *is* tracked here, that is
    a repo that has committed its local config, and we refuse rather than
    quietly change a file under version control.

    Everything outside the markers is the user's and is preserved byte for
    byte; only a pre-existing block of ours is replaced.
    """
    target = repo / LOCAL_BLOCK_FILE
    if path_is_tracked(repo, LOCAL_BLOCK_FILE):
        raise SystemExit(
            f"error: {LOCAL_BLOCK_FILE} is tracked in {repo}; refusing to edit a "
            "tracked file. Untrack it (git rm --cached) and re-run."
        )
    try:
        original = target.read_text(encoding="utf-8")
    except OSError:
        original = ""
    updated, action = local_block_text(original, consent=consent, where=target)
    # Against `original`, not against the migrated copy: a file whose only
    # change is the marker pair is byte-identical to `existing` and would not
    # be written, leaving the repository on the markers nothing reads.
    if not dry_run and updated != original:
        target.write_text(updated, encoding="utf-8")
    return action


def local_block_text(
    original: str, *, consent: str | None = None, where: Path | str = LOCAL_BLOCK_FILE
) -> tuple[str, str]:
    """`original` with the block created or refreshed, and which of the two it was.

    Text in, text out, so a reader that must not write -- `sd fleet stamp
    --dry-run` diffs this against the file on disk -- renders the same block
    `write_local_block` writes, from the one template.
    """
    existing = migrated(original)
    start = existing.find(BLOCK_BEGIN)
    end = existing.find(BLOCK_END)
    carried = carried_lines(existing[start + len(BLOCK_BEGIN) : end]) if start != -1 and end > start else {}
    block = f"{BLOCK_BEGIN}\n{consent_body(consent, carried)}{BLOCK_END}\n"
    if start != -1 and end > start:
        return existing[:start] + block + existing[end + len(BLOCK_END) + 1 :], "refreshed"
    if start != -1 or end != -1:
        raise SystemExit(
            f"error: {where} has a half-open sd-ai-command-pack block; "
            "fix the markers by hand, then re-run."
        )
    separator = "" if not existing or existing.endswith("\n\n") else "\n"
    return f"{existing}{separator}{block}", "added"


def path_is_tracked(repo: Path, relative: str) -> bool:
    """Whether git reports `relative` as tracked in `repo`.

    The two ways this can fail to get an answer are not the same answer.

    **No git at all is `False`.** `--repo` is about the local config file and
    not about git; a machine without the binary, like a directory that is not
    a repository, has nothing tracked, so the caller's refusal cannot fire and
    should not.

    **A git that will not finish is neither.** The bound exists so a hung read
    cannot hang an install, and the install still has to not act on what the
    read never said: the one caller writes a file unless this says tracked, so
    a timeout read as `False` would let it overwrite a tracked
    `CLAUDE.local.md` -- the exact edit the check is there to prevent. It
    stops instead, and says which read it could not finish.
    """
    try:
        done = subprocess.run(  # nosec B603 - fixed argv, no shell
            ["git", "-C", str(repo), "ls-files", "--error-unmatch", "--", relative],
            capture_output=True,
            timeout=GIT_TIMEOUT,
            check=False,
        )
    except OSError:
        return False
    except subprocess.SubprocessError as error:
        raise SystemExit(
            f"error: git could not say whether {relative} is tracked in {repo} "
            f"({error}); refusing to write it without that answer."
        ) from error
    return done.returncode == 0


# ----------------------------------------------------------------- consent

# Local answers restrict standing machine authorization. Render every pair
# through the canonical parser; malformed or unknown answers must not inherit.
CONSENT_KEY = "reviewers"

#: Any `key: value` line of the template, whole. The template's own lines only:
#: an operator's block is read by `sd_lib.scalar_lines`, the reader's grammar.
BLOCK_KEY_LINE = re.compile(r"^(?P<indent>[ \t]*)(?P<key>[a-z][a-z_]*):(?P<value>.*)\n", re.MULTILINE)


def consent_body(consent: str | None, carried: dict[str, str] | None = None) -> str:
    """The block's body: the answers this repository has, and nothing else.

    Quote an answer using the reader's grammar; None inherits, empty denies.
    Quoting preserves # and backslashes in recipients. Callable replacement
    prevents re.sub from treating recipient backslashes as group references.

    `carried` is the operator's own uncommented lines from the block being
    refreshed (`carried_lines`), the text after each colon as written. Each
    goes back out on its menu line uncommented, and a key the menu does not
    list goes out after it; a `reviewers` line yields to `consent` when this
    run was given one. Until sd:1340 only `reviewers` came across, and an
    uncommented `mode:` went out commented again on every refresh.

    Every other key goes out commented, which the reader treats as unset.
    Uncommented, they were answers nobody gave: `--repo` wrote `mode: full`
    into all sixteen repositories it touched, plus three `<placeholder>`
    values, and each of those keys resolves for itself when it is absent --
    `mode` from the remote, `check`, `test` and `lint` from the repository's
    own build file. A written-down copy of a resolved answer only drifts, and
    the fleet review that found this found the block missing from fourteen of
    sixteen repositories with nothing broken by its absence. `reviewers` is
    the one key with no fallback, because consent cannot be inferred, so it is
    the one key this writes live -- and only when a grant was given.
    """

    pending = dict(carried or {})

    def commented_unless_answered(match: re.Match) -> str:
        indent, key, value = match["indent"], match["key"], match["value"]
        if key == CONSENT_KEY and consent is not None:
            pending.pop(key, None)
            quoted = consent.replace("\\", "\\\\").replace('"', '\\"')
            return f'{indent}{CONSENT_KEY}: "{quoted}"\n'
        if key in pending:
            return f"{indent}{key}:{pending.pop(key)}\n"
        return f"{indent}# {key}:{value}\n"

    body = BLOCK_KEY_LINE.sub(commented_unless_answered, DEFAULT_BLOCK_BODY)
    return body + "".join(f"    {key}:{raw}\n" for key, raw in pending.items())


def without_legacy_prose(body: str) -> str:
    """`body` less the unmarked lines this installer once wrote into it.

    The block written until 2026-09-06 opened with prose the reader's grammar
    has no room for, so the reader raised on the body's second line and
    `--repo` stopped before `write_local_block`, the one place that could
    have replaced it: every repository set up before then failed its first
    refresh on the block the refresh exists to correct. Only our own lines
    come out; what is left, the operator's `reviewers` line among it, still
    goes through the reader whole, so a grant survives the refresh and a
    line the operator got wrong is refused exactly as it was before.
    """
    return "\n".join(line for line in body.split("\n") if line.strip() not in LEGACY_BLOCK_PROSE)


def carried_lines(body: str) -> dict[str, str]:
    """The operator's uncommented `key: value` lines, keyed, the value verbatim.

    A refresh rewrites the block from the template, and until sd:1340 it
    carried one answer across: `reviewers`, read by `standing_consent` and
    handed back in as `consent`. A `mode: guest` the operator had uncommented
    went out commented again on every `--repo` run, and nothing said so.
    Every uncommented line is an answer, so every one comes across, and the
    text after the colon comes across as written: re-rendering it would turn
    `guest` into `"guest"` on a line the operator typed. A line that only
    repeats the template's own value is not an answer and is not carried --
    `mode: full` and the `<placeholder>` values the installer once wrote are
    exactly the copies `consent_body` exists to retire.

    The reader takes the last occurrence of a repeated key, so the last one
    is resolved first and the template comparison runs on it alone: filtering
    line by line would skip a final `mode: full` and carry the `mode: guest`
    above it, resurrecting a setting the reader had already retired (codex
    review of sd:1340).

    The lines are split and the keys taken by the reader's own helper,
    `scalar_lines`, not by `BLOCK_KEY_LINE`: that regex ends a key at the
    colon, the reader strips it, and under the regex `check : make check`
    was no occurrence of `check` at all, so a refresh carried the
    `check: obsolete-command` above it -- the override undone (codex review
    of sd:1340, second round). One parser decides what a key is. A line
    that is not `key: value` is skipped here, not refused: `standing_consent`
    has already read the block whole and refused such a line before a
    `--repo` run gets this far, and the carry is not a second refusal.
    """
    lib = sibling("sd_lib")
    defaults = lib.parse_scalars(DEFAULT_BLOCK_BODY, comments=True)
    last: dict[str, str] = {}
    for key, raw in lib.scalar_lines(without_legacy_prose(body), comments=True, strict=False):
        last[key] = raw
    return {key: raw for key, raw in last.items()
            if lib.parse_scalars(f"{key}:{raw}", comments=True).get(key) != defaults.get(key)}


def standing_consent(repo: Path) -> str | None:
    """Read local consent through its canonical grammar, preserving empty denial.

    The markers are checked whole and refused whole -- a half-open or doubled
    pair is the operator's file -- and then the body is read with our own
    old prose taken out, and nothing else forgiven.
    """
    lib = sibling("sd_lib")
    try:
        text = migrated((repo / LOCAL_BLOCK_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        if (repo / LOCAL_BLOCK_FILE).is_symlink():
            raise lib.ConfigError("cannot read dangling local configuration link") from None
        return None
    body = lib.local_block_body(text)
    if body is None:
        return None
    fields = lib.parse_scalars(without_legacy_prose(body), comments=True, label=LOCAL_BLOCK_FILE)
    value = fields.get(CONSENT_KEY)
    return None if value == lib.parse_scalars(DEFAULT_BLOCK_BODY, comments=True).get(CONSENT_KEY) else value


def consent_offers(ctx: Context) -> tuple[list, str]:
    """Every enabled reviewer entry beside the recipient it reaches today, and why there are none.

    The reason is the registry's refusal, empty when it read: a typo in
    `providers.yaml` otherwise reads as nobody enabled (sd:3494).
    """
    sd_registry = sibling("sd_registry")
    found, reason = sd_registry.read_or_report(sd_registry.registry_path(ctx.home))
    return [sd_registry.recipient(entry) for entry in found.order("reviewer")], reason


def reads_back(line: str, chosen: list) -> bool:
    """Whether the block this line goes into reads back as exactly `chosen`.

    The whole chain, run before anything is written: the body the block will
    carry, through `sd_lib`, through `parse_consent`. Composed by the writer,
    checked by the reader.

    The defect that first justified this guard is now fixed at its source:
    `Allowance.__str__` quoted through `shlex.quote`, whose safe set *includes*
    the comma `consent_parts` splits on, so an executable holding one rendered
    bare and came back as two pairs -- `entry@x,y@z` read as `entry -> x`, a
    host nobody named, beside a fabricated `y -> z`. `sd_registry._one_word`
    now quotes on that module's own rule and the comma round-trips.

    The guard stays, because quoting cannot separate every shape. A recipient
    ending in `+` and exactly `FINGERPRINT_LENGTH` hex characters is spelled
    identically to recipient-plus-fingerprint, and the split happens after the
    quotes are gone: `host.example+abcdef12` reads back as the bare
    `host.example`. Only a `url` entry reaches it, a `start` entry having a
    real fingerprint appended after. Refusing to be the thing that writes such
    a line is still this function's job, whether the read comes back different
    or does not come back at all.
    """
    try:
        block = sibling("sd_lib").parse_local_block(
            f"{BLOCK_BEGIN}\n{consent_body(line)}{BLOCK_END}"
        )
        found = sibling("sd_registry").parse_consent(block.get(CONSENT_KEY))
        return found == {pair.entry: pair for pair in chosen}
    except Exception:
        return False


def chosen_consent(offers: list, answer: str, out) -> str | None:
    """The line allowing the offered entries `answer` names, or None.

    Names only, in the prompt and in `--reviewers` alike: a recipient comes
    off the registry and never off a keyboard, so what lands parses back as
    the pair that was offered. A name nobody offered is refused whole rather
    than guessed at, because the guess would be at where the diff may go.
    """
    wanted = set(re.split(r"[\s,]+", answer.strip())) - {""}
    unknown = sorted(wanted - {pair.entry for pair in offers})
    if unknown:
        print(f"no {CONSENT_KEY} line written: this registry offers no entry named "
              f"{', '.join(unknown)}, and half an answer consents to nothing", file=out)
        return None
    if not wanted:
        print(f"no {CONSENT_KEY} line written: this repository consents to nobody",
              file=out)
        return None
    chosen = [pair for pair in offers if pair.entry in wanted]
    line = ", ".join(str(pair) for pair in chosen)
    if not reads_back(line, chosen):
        print(f"no {CONSENT_KEY} line written: {line!r} does not read back as the "
              f"entries it was built from, so it consents to nobody it names", file=out)
        return None
    return line


def repo_consent(ctx: Context, repo: Path, answer: str | None, out) -> str | None:
    """Keep local restrictions; otherwise inherit explicit user policy or ask once."""
    standing = standing_consent(repo)
    if standing is not None:
        sibling("sd_registry").parse_consent(standing)
        print(f"{CONSENT_KEY} already answered here, kept as it stands", file=out)
        return standing
    if answer is not None and not answer.strip():
        print("this repository consents to nobody; explicit empty denial written", file=out)
        return ""
    env = dict(ctx.environ, HOME=str(ctx.home), XDG_CONFIG_HOME=str(config_home(ctx.home, ctx.environ)))
    if answer is None and sibling("sd_lib").core_setting("external_reviews", env) is not None:
        print("repository inherits the operator's external review policy", file=out)
        return None
    offers, reason = consent_offers(ctx)
    if not offers:
        print(f"no enabled reviewer entry to offer{f' ({reason})' if reason else ''}; no {CONSENT_KEY} line",
              file=out)
        if answer is not None:
            raise sibling("sd_lib").ConfigError("no offered reviewer matches; local block left unchanged")
        return None
    if answer is None:
        print("which of these may receive this repository's diff?", file=out)
        for pair in offers:
            print(f"  {pair}", file=out)
        print("names, space- or comma-separated; empty for none:", file=out)
        if not sys.stdin.isatty():
            print("no answer supplied; this repository consents to nobody", file=out)
            return None
        answer = sys.stdin.readline()
    chosen = chosen_consent(offers, answer, out)
    if chosen is None and answer.strip():
        raise sibling("sd_lib").ConfigError("invalid reviewer answer; local block left unchanged")
    return chosen if chosen is not None else ""


# ------------------------------------------------------------- the library

# The provider registry. `bin/sd_registry.py` reads it and states the same two
# constants; they are restated here rather than imported for the reason
# `state_home` is -- the installer is loaded by path and must run on a machine
# where nothing else in `bin/` is importable yet, and importing a sibling would
# make one of the things it installs a dependency of the installer.
# `tests/test_sd_install.py` asserts the two agree, which is what a restatement
# owes.
REGISTRY_NAME = "providers.yaml"
REGISTRY_RELATIVE = Path(".local/share/sd") / REGISTRY_NAME


def seed_registry(ctx: Context) -> tuple[bool, str]:
    """Put the checkout's registry in the home, once and never again.

    The file is identity: pins, bills, and the reason an entry ships disabled.
    It is edited by hand and read by both `sd_db` and the pack, so a reinstall
    that refreshed it would silently roll back a pin the operator changed this
    morning. Copied when absent, left alone when present, and the report says
    which -- an install that quietly did nothing is the same output as one that
    quietly overwrote.
    """
    source = ctx.checkout / REGISTRY_NAME
    target = ctx.home / REGISTRY_RELATIVE
    if target.exists():
        return False, f"provider registry already at {target}, left as it is"
    if not source.is_file():
        return False, f"no provider registry at {source}; no reviewer resolves"
    if ctx.dry_run:
        return True, f"would seed the provider registry at {target}"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    return True, f"provider registry seeded at {target}"


def registry_drift(ctx: Context) -> list[str]:
    """`--status` lines naming the entries the home registry and the shipped one do not share.

    `seed_registry` copies the file once and never again, so a reviewer the
    pack ships later stays unseen until merged by hand (sd:3494).
    """
    sd_registry = sibling("sd_registry")
    target = ctx.home / REGISTRY_RELATIVE
    try:
        shipped = set(sd_registry.read_file(sd_registry.shipped_path(ctx.checkout)).providers)
        here = set(sd_registry.read_file(target).providers)
    except sd_registry.RegistryError as error:
        return [f"registry: not compared ({error})"]
    lines = []
    if shipped - here:
        lines.append(f"registry: shipped, not in {target}: {', '.join(sorted(shipped - here))}; "
                     "merge by hand, --user never overwrites it")
    if here - shipped:
        lines.append(f"registry: in {target}, not shipped: {', '.join(sorted(here - shipped))}")
    return lines


def open_library(ctx: Context):
    """The pack's connection to the one database, or None with a reason.

    Imported here rather than at module scope, so the installer still renders
    skills on a machine where the import fails.

    Through `sd_lib.import_sd_db`, loaded as a sibling like every other
    `sd_lib` read here, so the render under a PATH `python3` reads the
    checkout's `lib/` (sd:746, sd:3280). Its sentence says which of the two
    faults it was: nothing to import, or a `lib/` copy that would not.
    """
    imported = sibling("sd_lib").import_sd_db()
    if imported.module is None:
        return None, f"{imported.problem}; trials unavailable"
    sd_db = imported.module
    path = sd_db.default_path(ctx.home)
    if not path.exists():
        return None, f"no database at {path}; run `bin/sd-db init` for trials"
    try:
        return sd_db.connect(path), ""
    except Exception as problem:  # pragma: no cover - a corrupt file
        return None, f"sd_db could not open {path}: {problem}"


def expire_trials(connection, out, *, dry_run: bool = False) -> list[str]:
    """Remove every expired trial that earned no use, and say which.

    Criterion 25's second half. The window is the trial's own `started`, not
    all of history: a use from before the trial began is not evidence the
    trial earned anything, and counting it would keep a skill installed on the
    strength of the very usage that made somebody trial it in the first place.
    """
    import sd_db  # noqa: PLC0415 - only reached when the import already worked

    removed: list[str] = []
    now = sd_db.writes.now()
    for row in sd_db.trials(connection):
        if row["expires"] > now:
            continue
        if sd_db.skill_use_since(connection, row["skill"], row["started"]):
            continue
        if not dry_run:
            sd_db.end_trial(connection, row["skill"])
        removed.append(row["skill"])
        print(
            f"{'would remove' if dry_run else 'removed'} {row['skill']}: "
            f"trial expired {row['expires'][:10]} with no use",
            file=out,
        )
    return removed


# ------------------------------------------------------------------- commands


@dataclass
class Context:
    checkout: Path
    home: Path
    environ: dict[str, str]
    dry_run: bool = False
    # `--bin-dir`, when given. `link_directory` is what the link step reads.
    bin_dir: Path | None = None

    @property
    def sandboxed(self) -> bool:
        """True whenever this run targets somewhere other than the real home.

        Derived rather than passed, because the one thing that can escape a
        scratch install is git's global config: it is per-user, not
        per-`$HOME`-argument, so an unsandboxed lookup finds the real
        `~/.gitignore_global` no matter which home the renders are going to.
        Deriving it from the home itself means a Context built anywhere -- the
        CLI, a test, a future caller -- cannot get this wrong by forgetting a
        flag. An earlier version took it as a field and a test promptly built a
        Context without it, appending a line to the developer's actual global
        excludes.
        """
        return sandboxed(self.home)

    @property
    def homes(self) -> list[PlatformHome]:
        return platform_homes(self.home, self.environ)

    @property
    def agents(self) -> list[PlatformHome]:
        return agent_homes(self.home)

    @property
    def receipt(self) -> Path:
        return receipt_path(self.home, self.environ)

    @property
    def settings(self) -> Path:
        return self.home / ".claude" / "settings.json"


def link_directory(ctx: Context, receipt: dict) -> Path:
    """Where `--user` links the `bin/` commands.

    `--bin-dir` when given; else the directory the last run linked into, which
    the receipt records as `binDir`; else `~/.local/bin`. Reading the receipt
    is what makes a plain `--user` after `--user --bin-dir X` keep X's links
    rather than retire them and re-link into the default (C-30). A different
    flag relocates in one run: the new rows go to the new directory and
    `prune_links` retires the old ones.
    """
    if ctx.bin_dir is not None:
        return ctx.bin_dir
    recorded = receipt.get("binDir")
    if isinstance(recorded, str) and recorded:
        return Path(recorded)
    return ctx.home / ".local" / "bin"


def cmd_user(ctx: Context, out) -> int:
    """Render what the paths name plus what is on trial, and converge.

    This reads the library from the checkout's `lib/`; it never installs
    one (sd:3280). A render that ran `pip` once replaced `sd_db` underneath a
    parallel test shard, which failed as `No module named
    'sd_db.testing.home'`. A machine whose library will not import is told so
    and gets its skills.
    """
    # Before the library: `expire_trials` writes, and a refusal writes nothing.
    recorded = read_receipt(ctx.receipt)
    bin_dir = link_directory(ctx, recorded)
    # The serving tree takes over the links an earlier install recorded, such
    # as one from the working checkout before sd:3009; any other checkout
    # still refuses them, so a worktree's `--user` moves no machine link (sd:3141).
    serving = ctx.checkout.resolve() == serving_tree(ctx.home, ctx.environ).resolve()
    plans = link_plan(ctx.checkout, bin_dir, {
        row["path"]: row["target"] for row in owned_entries(recorded)
        if row.get("kind") == "link" and isinstance(row.get("path"), str) and isinstance(row.get("target"), str)
    } if serving else None)
    for plan in plans:
        if plan.state == "foreign":
            print(
                f"error: {plan.path} exists and is not a link to {plan.target}; "
                "move it or pass --bin-dir",
                file=out,
            )
            return 1

    connection, reason = open_library(ctx)
    if reason:
        print(f"warning: {reason}", file=out)
    trials: list[str] = []
    if connection is not None:
        import sd_db  # noqa: PLC0415 - only reached when the import worked

        trials = [row["skill"] for row in sd_db.active_trials(connection)]

    try:
        surfaces = discover_surfaces(ctx.checkout, trials)
        unnamed = unnamed_directories(ctx.checkout)
        absent = missing_skills(ctx.checkout)
    except PathsRefused as problem:
        # One boundary for all three, because they read the same file. Catching
        # each separately would report the same missing file three times, and a
        # checkout with no `skills/` at all reaches the surfaces refusal below
        # without ever needing the paths.
        if (ctx.checkout / "skills").is_dir():
            print(f"error: {problem}", file=out)
            return 1
        surfaces, unnamed, absent = [], [], []
    if unnamed:
        # Refused, not warned. A directory under `skills/` that no path names
        # is a skill somebody added without deciding it belongs on a path, and
        # rendering the rest would install a set nobody chose while reporting
        # success. Criterion 24 asserts this failure from `make check`.
        print(
            "error: under skills/ and on no path: "
            + ", ".join(unnamed)
            + f" -- add each to {PATHS_FILE} or move it to {CONTRIB_DIR}/",
            file=out,
        )
        return 1
    if absent:
        print(
            f"error: {PATHS_FILE} names skills that are in neither skills/ nor "
            f"{CONTRIB_DIR}/: " + ", ".join(absent),
            file=out,
        )
        return 1
    if not surfaces:
        print(
            f"error: no skills/sd-*/{SKILL_FILE} under {ctx.checkout}; "
            "is this the pack checkout?",
            file=out,
        )
        return 1

    # Reported, not fatal, on the same reasoning `sd-dashboard` uses for a
    # tracker it cannot reach: every other skill on the paths installs
    # correctly, and refusing all of them because one cites a file nobody
    # shipped would make the installer withhold what it can still do. CI keeps
    # it at zero -- `tests/test_sd_install.py` fails on any citation this
    # cannot resolve -- so the warning is for a checkout in the middle of an
    # edit, not a licence.
    #
    # `uncited` and not `problem`: the paths refusal above binds `problem` in
    # an `except` clause, and Python unbinds it at the end of that clause, so
    # reusing the name here is a read of a deleted variable on every path that
    # took the refusal.
    for uncited in missing_citations(surfaces):
        print(f"warning: {uncited} is cited but not shipped", file=out)

    agents = discover_agents(ctx.checkout)
    try:
        render_files = render_plan(surfaces, ctx.homes, "skill")
        render_files += render_plan(agents, ctx.agents, "agent")
        render_collisions(render_files, owned_entries(recorded), legacy_targets(ctx.home, ctx.environ))
    except (MetadataRefused, OSError) as problem:
        print(f"error: {problem}", file=out)
        return 1
    if connection is not None:
        expired = set(expire_trials(connection, out, dry_run=ctx.dry_run))
        expired -= named_skills(ctx.checkout)
        surfaces = [surface for surface in surfaces if surface.name not in expired]
        render_files = render_plan(surfaces, ctx.homes, "skill")
        render_files += render_plan(agents, ctx.agents, "agent")
    with ExitStack() as recovery:
        if not ctx.dry_run:
            backups = [(path, data, path.read_bytes() if path.exists() else None)
                       for path, data, _ in render_files]
            recovery.callback(restore_policies, backups, out)
        written = write_render_plan(render_files, ctx.dry_run)
        current = {str(item.path) for item in written}

        # Every render and every link recovers until the receipt records
        # ownership, including failures after linking, so a failed install
        # leaves no half (sd:1118).
        try:
            links = link_commands(plans, bin_dir, recovery, dry_run=ctx.dry_run)
        except LinkFailed as problem:
            print(f"error: {problem}", file=out)
            return 1

        previous = owned_entries(recorded)
        # A move to another checkout drops the hooks the receipt recorded for
        # the last one, after adding the new ones so each group keeps its place;
        # the settings bytes recover with the renders (sd:1118).
        specs = hook_specs(ctx.checkout)
        stale = {row["command"] for row in previous
                 if row.get("kind") == "hook" and isinstance(row.get("command"), str)}
        stale -= {command for command, _, _ in specs}
        if not ctx.dry_run:
            settings_before = ctx.settings.read_bytes() if ctx.settings.exists() else None
        try:
            hook_changed = install_hook(ctx.settings, specs, dry_run=ctx.dry_run)
            hook_changed = remove_hook(ctx.settings, stale, dry_run=ctx.dry_run) or hook_changed
        finally:
            if not ctx.dry_run and ctx.settings.exists():
                backups.append((ctx.settings, ctx.settings.read_bytes(), settings_before))

        excludes = excludes_file(ctx.home, ctx.environ, sandboxed=ctx.sandboxed)
        excludes_changed = ensure_excludes_line(excludes, dry_run=ctx.dry_run)
        set_excludes_config(excludes, dry_run=ctx.dry_run, sandboxed=ctx.sandboxed)

        # Seeded here because the registry is what a machine with no library
        # still needs: the file-only reader answers
        # from it, and `sd-db init` seeds its rows from it when the library does
        # arrive. Not recorded in `owned`: the installer removes what it owns on
        # uninstall, and this file is the operator's the moment it lands.
        seeded_registry, registry_report = seed_registry(ctx)

        owned = [
            {"path": str(item.path), "sha256": item.sha256, "kind": item.kind}
            for item in written
        ]
        owned += links
        # One receipt entry per command and not per spec: two events share
        # `bin/sd-skill-use`, and an uninstall that saw it twice would report a
        # file count one higher than the number of files it touched.
        for command in sorted({command for command, _, _ in specs}):
            owned.append(
                {"path": str(ctx.settings), "kind": "hook", "command": command})
        # Sorted, so the receipt is canonical rather than merely repeatable. Render
        # order is platform-major and stable today, which makes two runs agree by
        # accident; reordering `platform_homes` or nesting the render loop the other
        # way would churn every row without changing a single installed file, and a
        # diff that noisy is a diff nobody reads.
        owned.sort(key=lambda row: (row["path"], row.get("kind", "")))
        payload = {
            "schema": RECEIPT_SCHEMA,
            "checkout": str(ctx.checkout),
            **git_context(ctx.checkout),
            "platformHomes": {home.key: str(home.root) for home in ctx.homes},
            "binDir": str(bin_dir),
            "owned": owned,
        }
        if not ctx.dry_run:
            write_receipt(ctx.receipt, payload)
        recovery.pop_all()

        # After the receipt, so a failed install prunes nothing of the last
        # one, which keeps its receipt and stays whole (sd:1118).
        retry: list[dict] = []
        skipped = prune_stale(previous, current, dry_run=ctx.dry_run, retry=retry)
        skipped += prune_links(previous, {row["path"] for row in links}, dry_run=ctx.dry_run, retry=retry)
        # A row that could not be removed stays in the receipt, so the next
        # install tries it again (sd:2927).
        if retry and not ctx.dry_run:
            payload["owned"] = sorted(owned + retry, key=lambda row: (row["path"], row.get("kind", "")))
            write_receipt(ctx.receipt, payload)
        # After the renders, so a predecessor goes only once its successor is
        # on disk; no receipt names it, so `prune_stale` above never sees it.
        retired, left = retire_predecessors(agents, ctx.agents, dry_run=ctx.dry_run)
        skipped += left

    prefix = "would render" if ctx.dry_run else "rendered"
    print(
        f"{prefix} {len(surfaces)} surfaces to {len(ctx.homes)} platforms "
        f"({len(written)} files)",
        file=out,
    )
    for home in ctx.homes:
        print(f"  {home.key}: {home.root}", file=out)
    if agents:
        print(f"{prefix} {len(agents)} agents", file=out)
        for home in ctx.agents:
            print(f"  {home.key}: {home.root}", file=out)
    for path in retired:
        print(f"  {'would retire' if ctx.dry_run else 'retired'} predecessor: {path}", file=out)
    if links:
        kept = sum(1 for plan in plans if plan.state == "ours")
        print(
            f"{'would link' if ctx.dry_run else 'linked'} {len(links)} commands "
            f"into {bin_dir}"
            + (f" ({kept} already linked)" if kept else ""),
            file=out,
        )
        entries = [Path(part) for part in ctx.environ.get("PATH", "").split(os.pathsep) if part]
        if not any(_resolves_to(entry, bin_dir) for entry in entries):
            print(f"  warning: {bin_dir} is not on PATH in this shell", file=out)
    if hook_changed:
        events = sorted({event for _, event, _ in specs})
        print(f"  hooks registered: {', '.join(events)}", file=out)
    if excludes_changed:
        print(f"  global excludes: {EXCLUDES_LINE} -> {excludes}", file=out)
    # Printed whichever way it went. `seed_registry` says its report "says
    # which -- an install that quietly did nothing is the same output as one
    # that quietly overwrote", and printing only the seeding case made the
    # sentence false for the two outcomes it was written for. The one that
    # cost most was the missing source: no registry, no reviewer resolves, and
    # nothing on screen to say so.
    print(f"  {registry_report}", file=out)
    for path, reason in skipped:
        print(f"  left in place ({reason}): {path}", file=out)
    return 0


def command_report(checkout: Path, environ: dict[str, str]) -> str:
    """One line on how this checkout's commands, `bin/sd` and `bin/sd-*`, are reached.

    `--user` links every executable in `bin/` into one directory, `~/.local/bin`
    unless `--bin-dir` names another, and records each link in the receipt.
    Whether those links resolve is the shell's PATH, which the installer never
    edits, so the receipt is not evidence that `sd-handoff` resolves and this
    line is: it asks PATH for each command by name and says how many of them
    reach this checkout. A checkout that was never `--user` installed is told
    to invoke by path, the way the installed hooks do.

    Counted per command and not per directory, because a link in `~/.local/bin`
    is how the commands are reached and no PATH entry ever resolves to `bin/`
    for it; the same per-name test decides whether a name is ours or a shadow.
    Enumerated at runtime from `bin/` (its extensionless executables; the
    `sd_*.py` beside them are modules) and from `PATH`, never from a list here.
    """
    binaries = bin_commands(checkout)
    if not binaries:
        return "commands: none in bin/"

    own = (checkout / "bin").resolve()
    # The absolute components only, for both tests. `shutil.which` reads an
    # empty component, and a relative one such as `.`, as the working
    # directory, and a command sitting there is nobody's install; the
    # directory test never counted it, and the shadow test used to.
    search = os.pathsep.join(
        part for part in environ.get("PATH", "").split(os.pathsep) if os.path.isabs(part)
    )

    # A command that resolves somewhere else is worse than one that does not
    # resolve at all: it runs, and it runs another checkout's code.
    #
    # Resolve the executable, not the directory holding it. A symlink in some
    # other `bin` pointing back into this checkout is this checkout's command
    # reached by another name, not a competing install -- and its parent
    # directory resolves to that other `bin`, so testing the directory calls
    # it a shadow when it is not.
    ours: list[str] = []
    elsewhere: list[str] = []
    for name in binaries:
        found = shutil.which(name, path=search)
        if found is None:
            continue
        (ours if _resolves_to(Path(found), own / name) else elsewhere).append(name)

    if len(ours) == len(binaries):
        report = (
            f"commands: {len(binaries)} in bin/, {len(ours)} resolve on PATH "
            "from this checkout"
        )
    elif ours:
        missing = [name for name in binaries if name not in ours and name not in elsewhere]
        report = (
            f"commands: {len(binaries)} in bin/, {len(ours)} of {len(binaries)} "
            "resolve on PATH from this checkout"
            + (f" (missing: {', '.join(missing)})" if missing else "")
        )
    else:
        report = (
            f"commands: {len(binaries)} in bin/, not on PATH -- "
            f"invoke by path (bin/{binaries[0]})"
        )
    if elsewhere:
        report += f"  [{len(elsewhere)} shadowed by another install: {elsewhere[0]}]"
    return report


def _resolves_to(candidate: Path, target: Path) -> bool:
    """Same path once symlinks on both sides are followed, as far as they go."""
    return candidate.resolve() == target.resolve()


VERIFY_HELP_COMMANDS = frozenset({"sd", "sd-review", "sd-ship"})
VERIFY_TIMEOUT = 5


#: The next step for the failures an operator meets most; text mode prints it under the code (sd:3494).
VERIFY_REMEDIES = {
    "receipt_foreign_checkout": "the last install ran from the recorded checkout; verify there, or run --user here",
    "source_commit_changed": "the checkout moved since the last install; run `make setup` to render it",
    "render_modified": "move it aside, then run `make setup` to render it again",
}


def verify_result(component: str, code: str = "ok", **details) -> dict:
    return {"component": component, "status": "passed" if code == "ok" else "failed",
            "code": code, **details}


def verify_source(ctx: Context, receipt: dict) -> dict:
    """Read exact source identity without trusting the receipt's dirty flag."""
    try:
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=ctx.checkout, capture_output=True,
            text=True, timeout=VERIFY_TIMEOUT, check=False,
        )
        state = subprocess.run(
            ["git", "--no-optional-locks", "status", "--porcelain"], cwd=ctx.checkout,
            capture_output=True, text=True, timeout=VERIFY_TIMEOUT, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return verify_result("source", "source_unreadable", detail=str(error))
    if head.returncode or state.returncode or not head.stdout.strip():
        return verify_result("source", "source_unreadable")
    commit = head.stdout.strip()
    if commit != receipt.get("commit"):
        return verify_result("source", "source_commit_changed", current=commit,
                             installed=receipt.get("commit"))
    if state.stdout or receipt.get("dirty") is not False:
        return verify_result("source", "source_not_clean", commit=commit)
    return verify_result("source", commit=commit)


def verify_receipt(ctx: Context, receipt: dict) -> dict:
    if not receipt:
        return verify_result("receipt", "receipt_missing_or_unreadable", path=str(ctx.receipt))
    if type(receipt.get("schema")) is not int or receipt.get("schema") != RECEIPT_SCHEMA:
        return verify_result("receipt", "receipt_schema_unsupported")
    if receipt.get("checkout") != str(ctx.checkout):
        return verify_result("receipt", "receipt_foreign_checkout", recorded=receipt.get("checkout"))
    entries = receipt.get("owned")
    if not isinstance(entries, list) or not entries:
        return verify_result("receipt", "receipt_malformed")
    keys = []
    for row in entries:
        if not isinstance(row, dict) or not isinstance(row.get("path"), str) or not isinstance(row.get("kind"), str) or not isinstance(row.get("command", ""), str):
            return verify_result("receipt", "receipt_malformed")
        keys.append((row["path"], row.get("command", "") if row["kind"] == "hook" else ""))
    if len(set(keys)) != len(keys):
        return verify_result("receipt", "receipt_duplicate_rows")
    return verify_result("receipt", path=str(ctx.receipt))


def verification_payload(ctx: Context, receipt: dict) -> list:
    """Include installed trials without opening or migrating the live database."""
    root = ctx.home / ".claude" / "skills"
    trials = []
    for row in receipt["owned"]:
        path = Path(row["path"])
        if row["kind"] == "skill:claude" and path.parent.parent == root:
            trials.append(path.parent.name)
    surfaces = discover_surfaces(ctx.checkout, trials)
    found = {surface.name for surface in surfaces}
    missing = (named_skills(ctx.checkout) | set(trials)) - found
    if missing:
        raise MetadataRefused("missing source skills: " + ", ".join(sorted(missing)))
    return (render_plan(surfaces, ctx.homes, "skill")
            + render_plan(discover_agents(ctx.checkout), ctx.agents, "agent"))


def verify_rendered(ctx: Context, receipt: dict) -> list[dict]:
    try:
        payload = verification_payload(ctx, receipt)
    except (OSError, MetadataRefused, PathsRefused) as error:
        return [verify_result("renders", "source_payload_invalid", detail=str(error))]
    recorded = {row["path"]: row for row in receipt["owned"] if row["kind"] not in ("link", "hook")}
    results = []
    for path, data, kind in payload:
        row = recorded.pop(str(path), {})
        expected = digest(data)
        if row.get("kind") != kind or row.get("sha256") != expected:
            code = "render_receipt_changed"
        else:
            try:
                code = "ok" if not path.is_symlink() and digest(path.read_bytes()) == expected else "render_modified"
            except OSError:
                code = "render_missing_or_unreadable"
        results.append(verify_result("render", code, path=str(path)))
    results.extend(verify_result("render", "render_foreign_receipt_path", path=path) for path in recorded)
    return results


def verify_interpreter(source: Path, search: str) -> str:
    """Inspect all command interpreters without executing hook entrypoints."""
    try:
        first = source.read_bytes().split(b"\n", 1)[0].decode("utf-8")
        argv = shlex.split(first[2:]) if first.startswith("#!") else []
    except (OSError, ValueError):
        return "interpreter_unreadable"
    if not argv:
        return "interpreter_unsupported"
    program = argv[0]
    if program == "/usr/bin/env":
        if len(argv) != 2 or argv[1].startswith("-"):
            return "interpreter_unsupported"
        program = shutil.which(argv[1], path=search) or ""
    if not program or not os.path.isabs(program) or not Path(program).is_file() or not os.access(program, os.X_OK):
        return "interpreter_missing"
    return "ok"


def verify_hooks(ctx: Context, receipt: dict) -> dict:
    expected = {(str(ctx.settings), command) for command, _, _ in hook_specs(ctx.checkout)}
    recorded = {(row["path"], row.get("command")) for row in receipt["owned"] if row["kind"] == "hook"}
    if recorded != expected:
        return verify_result("hooks", "hook_receipt_changed")
    try:
        settings = json.loads(ctx.settings.read_text(encoding="utf-8"))
        hooks = settings["hooks"]
        for command, event, matchers in hook_specs(ctx.checkout):
            for matcher in matchers:
                count = sum(
                    entry == {"type": "command", "command": command}
                    for group in hooks[event] if group.get("matcher") == matcher
                    for entry in group["hooks"]
                )
                if count != 1:
                    return verify_result("hooks", "hook_missing_or_modified")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return verify_result("hooks", "hook_unreadable")
    return verify_result("hooks")


def verify_commands(ctx: Context, receipt: dict) -> tuple[list[dict], dict[str, str]]:
    search = ctx.environ.get("PATH", "")
    unsupported = [part for part in search.split(os.pathsep) if not os.path.isabs(part)]
    if unsupported:
        # Relative entries can resolve differently in the help subprocess's cwd.
        return [verify_result("path", "path_unsupported_components", entries=unsupported)], {}
    recorded = {row["path"]: row for row in receipt["owned"] if row["kind"] == "link"}
    resolved = {}
    results = []
    for name in bin_commands(ctx.checkout):
        source = ctx.checkout / "bin" / name
        link = link_directory(ctx, receipt) / name
        row = recorded.pop(str(link), {})
        found = shutil.which(name, path=search)
        code = "ok"
        if row.get("target") != str(source) or not link.is_symlink() or not _resolves_to(link, source):
            code = "command_link_changed"
        elif found is None:
            code = "command_not_on_path"
        elif not _resolves_to(Path(found), source):
            code = "command_shadowed"
        else:
            code = verify_interpreter(source, search)
            resolved[name] = found
        results.append(verify_result("command", code, name=name, resolved=found))
    results.extend(verify_result("command", "command_foreign_receipt_path", path=path) for path in recorded)
    return results, resolved


def verify_help(ctx: Context, name: str, path: str) -> dict:
    """Only fixed help argv; never invoke hooks or an operational verb."""
    try:
        completed = subprocess.run(
            [path, "--help"], cwd=ctx.checkout, env={**ctx.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=VERIFY_TIMEOUT, check=False,
        )
    except subprocess.TimeoutExpired:
        return verify_result("smoke", "help_timeout", name=name)
    except OSError as error:
        return verify_result("smoke", "help_unavailable", name=name, detail=str(error))
    return verify_result("smoke", "ok" if completed.returncode == 0 else "help_failed",
                         name=name, exit_code=completed.returncode)


def cmd_verify(ctx: Context, out, *, as_json: bool = False) -> int:
    """Fail closed on installation drift; no DB, provider, or installation effects."""
    receipt = read_receipt(ctx.receipt)
    checks = [verify_receipt(ctx, receipt)]
    resolved: dict[str, str] = {}
    if checks[0]["status"] == "passed":
        checks.append(verify_source(ctx, receipt))
        checks.extend(verify_rendered(ctx, receipt))
        checks.append(verify_hooks(ctx, receipt))
        commands, resolved = verify_commands(ctx, receipt)
        checks.extend(commands)
    ready = all(check["status"] == "passed" for check in checks)
    if ready:
        checks.extend(verify_help(ctx, name, resolved[name]) for name in sorted(VERIFY_HELP_COMMANDS & resolved.keys()))
        checks.append({**verify_source(ctx, receipt), "component": "source_after_smoke"})
    passed = all(check["status"] == "passed" for check in checks)
    result = {"schema_version": 1, "status": "verified" if passed else "failed", "checks": checks,
              "smoke": {"status": "complete" if ready else "not_run",
                        "unsmoked": sorted(set(bin_commands(ctx.checkout)) - VERIFY_HELP_COMMANDS)}}
    # Reported, never failed: the tree serves the working checkout's HEAD, so a
    # pin sits behind origin on purpose (sd:3111); the count says how far (sd:3493).
    behind = serving_behind(ctx)
    if behind is not None:
        result["serving"] = behind
    if as_json:
        print(json.dumps(result, sort_keys=True), file=out)
    else:
        print(f"installation: {result['status']}", file=out)
        if behind is not None:
            print(f"  {serving_line(behind)}", file=out)
        for check in checks:
            if check["status"] == "failed":
                extra = ", ".join(f"{key}={value}" for key, value in check.items()
                                  if key not in ("component", "status", "code"))
                print(f"  {check['component']}: {check['code']}" + (f" ({extra})" if extra else ""), file=out)
                if check["code"] in VERIFY_REMEDIES:
                    print(f"    fix: {VERIFY_REMEDIES[check['code']]}", file=out)
    return 0 if passed else 1


def serving_behind(ctx: Context) -> dict | None:
    """How far the serving tree sits behind `origin/main`, after a bounded fetch; None elsewhere.

    `--verify` compares the receipt with the checkout it runs from, so a tree
    many commits behind passed every check (sd:3493). A fetch or count that
    fails is unknown, with its reason, never zero.
    """
    if ctx.checkout.resolve() != serving_tree(ctx.home, ctx.environ).resolve():
        return None
    quiet = {**os.environ, **ctx.environ, "GIT_TERMINAL_PROMPT": "0"}
    code, _, err = _git_in(ctx.checkout, ["fetch", "--quiet", "origin", "main"], GIT_TIMEOUT, quiet)
    if code:
        return {"behind": None, "error": f"fetch failed: {err or 'no reason given'}"}
    code, count, err = _git(ctx, ["rev-list", "--count", "HEAD..origin/main"])
    if code or not count.isdigit():
        return {"behind": None, "error": f"count failed: {err or count or 'no output'}"}
    return {"behind": int(count)}


def serving_line(behind: dict) -> str:
    if behind["behind"] is None:
        return f"serving tree: behind origin/main unknown ({behind['error']})"
    return (f"serving tree: {behind['behind']} commit(s) behind origin/main; "
            "run `make setup` in your working checkout to move it")


def cmd_status(ctx: Context, out) -> int:
    """Report what is installed, what drifted, and what legacy residue remains."""
    receipt = read_receipt(ctx.receipt)
    if not receipt:
        print(f"not installed (no receipt at {ctx.receipt})", file=out)
    else:
        print(f"checkout: {receipt.get('checkout', '?')}", file=out)
        live = git_context(ctx.checkout)
        recorded_commit = receipt.get("commit", "")
        print(
            f"commit:   {recorded_commit or '?'}"
            + ("" if recorded_commit == live["commit"] else f"  (now {live['commit']})"),
            file=out,
        )
        if live["dirty"]:
            print("checkout is dirty", file=out)
    behind = serving_behind(ctx)
    if behind is not None:
        print(serving_line(behind), file=out)

    surfaces = discover_surfaces(ctx.checkout)
    try:
        # What `--user` renders: agents too, and installed trials once the
        # receipt is this checkout's (sd:3494).
        if verify_receipt(ctx, receipt)["status"] == "passed":
            planned = verification_payload(ctx, receipt)
        else:
            planned = (render_plan(surfaces, ctx.homes, "skill")
                       + render_plan(discover_agents(ctx.checkout), ctx.agents, "agent"))
        expected = {str(path): digest(data) for path, data, _ in planned}
    except MetadataRefused as error:
        print(f"surfaces: metadata cannot render ({error})", file=out)
        print(f"surfaces: {len(surfaces)} in checkout; rendered comparison unavailable", file=out)
        print(command_report(ctx.checkout, ctx.environ), file=out)
        print("legacy: classification unavailable (rendering failed)", file=out)
        return 0
    missing = 0
    drifted = 0
    for path, sha in expected.items():
        target = Path(path)
        if not target.exists():
            missing += 1
        elif digest(target.read_bytes()) != sha:
            drifted += 1
    print(
        f"surfaces: {len(surfaces)} in checkout, {len(expected)} rendered files, "
        f"{missing} missing, {drifted} modified",
        file=out,
    )
    print(command_report(ctx.checkout, ctx.environ), file=out)
    for line in registry_drift(ctx):
        print(line, file=out)

    # A dry run of the retirement `--user` performs, so the two cannot disagree
    # about which copies count as unmodified.
    retirable, kept = retire_predecessors(
        discover_agents(ctx.checkout), ctx.agents, dry_run=True)
    for path in retirable:
        print(f"predecessor: {path} remains -- run --user to retire it", file=out)
    for path, reason in kept:
        print(f"predecessor: {path} remains ({reason}) -- remove it by hand", file=out)

    legacy = [
        path
        for path, _ in legacy_targets(ctx.home, ctx.environ)
        if path.exists() and str(path) not in expected
    ]
    if legacy:
        print(
            f"legacy: {len(legacy)} file(s) from the old fleet installer remain "
            "-- run --adopt-legacy to reconcile",
            file=out,
        )
    return 0


def _git(ctx: Context, args: list[str], timeout: float = GIT_TIMEOUT) -> tuple[int, str, str]:
    """`git -C <checkout> <args>`: exit, stdout, stderr; a git that cannot run or finish is exit 1 with the reason."""
    return _git_in(ctx.checkout, args, timeout)


def _git_in(directory: Path, args: list[str], timeout: float = GIT_TIMEOUT,
            environ: dict[str, str] | None = None) -> tuple[int, str, str]:
    """`_git` for a directory other than the checkout."""
    try:
        done = subprocess.run(  # nosec B603 - fixed argv, no shell
            ["git", "-C", str(directory), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=environ,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return 1, "", f"could not finish: {error}"
    return done.returncode, done.stdout.strip(), done.stderr.strip()


def cmd_pull(ctx: Context, out) -> int:
    """Fast-forward the serving checkout, then re-render.

    Refuses off main and refuses dirty, because the serving checkout is what
    every rendered surface points at: fast-forwarding a branch someone is
    working on, or one with uncommitted edits, would change what is installed
    on the machine as a side effect of an update. A detached serving tree
    moves with `git checkout` and `make setup` instead (`cmd_serve`).
    """
    live = git_context(ctx.checkout)
    if live["branch"] == "HEAD":
        # `--serve` detaches the serving tree on purpose (sd:3111), and
        # `rev-parse --abbrev-ref` names a detached HEAD `HEAD` (sd:3493).
        print(
            "error: serving checkout is detached; --pull refuses to move it. "
            "Run `make setup` in your working checkout.",
            file=out,
        )
        return 1
    if live["branch"] != "main":
        print(
            f"error: serving checkout is on {live['branch'] or '(unknown)'}, not main; "
            "--pull refuses to move it.",
            file=out,
        )
        return 1
    if live["dirty"]:
        print("error: serving checkout has uncommitted changes; --pull refuses.", file=out)
        return 1
    if ctx.dry_run:
        print(f"would fast-forward {ctx.checkout} and re-render", file=out)
        return 0
    try:
        done = subprocess.run(  # nosec B603 - fixed argv, no shell
            ["git", "-C", str(ctx.checkout), "pull", "--ff-only"],
            capture_output=True,
            text=True,
            timeout=PULL_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        print(f"error: git pull --ff-only could not finish: {error}", file=out)
        return 1
    if done.returncode != 0:
        print(f"error: git pull --ff-only failed:\n{done.stderr.strip()}", file=out)
        return 1
    print(done.stdout.strip(), file=out)
    return cmd_user(ctx, out)


#: What a calling `make` hands its children. `make setup VENV=...` puts the
#: override in `MAKEFLAGS`, and the tree's `make setup` would build that path.
MAKE_VARIABLES = frozenset({"MAKEFLAGS", "MFLAGS", "MAKELEVEL", "MAKEOVERRIDES", "VENV"})

#: Set to `1` by repo-sync's refresh and follow, which hold every lane's runner
#: lock while their `make setup` runs (sd:3099, sd:3168), so `--serve` tries none.
LANES_HELD = "REPO_SYNC_LANES_HELD"

#: The two environments an sd:1118 serving tree alternated between; sd:3009 retired them.
RETIRED_SLOTS = (".venv-a", ".venv-b")


def _forwarded(ctx: Context) -> list[str]:
    """The flags another installer needs to act on the same home and link directory as this run."""
    argv = ["--home", str(ctx.home)] if ctx.sandboxed else []
    return argv + (["--bin-dir", str(ctx.bin_dir)] if ctx.bin_dir is not None else [])


def _clone_serving_tree(ctx: Context, tree: Path, out) -> bool:
    """Clone this checkout's origin into `tree`, nothing checked out yet; False with the reason on `out`.

    Built in a fresh directory beside `tree` and renamed into place, so a
    clone cut short leaves no half-made serving tree for the next run to
    mistake for one; the error names what it left.
    """
    code, url, err = _git(ctx, ["remote", "get-url", "origin"])
    if code or not url:
        print(f"error: {ctx.checkout} has no origin remote to clone the serving checkout from{': ' + err if err else ''}; "
              "add one with `git remote add origin <url>`, then re-run.", file=out)
        return False
    # A relative local path, such as `../pack.git`, names a place from the
    # checkout, and the clone runs elsewhere (sd:2913). A `scheme://` URL and
    # git's scp form, a colon before any slash, are not paths.
    if "://" not in url and ":" not in url.split("/", 1)[0]:
        url = os.path.normpath(os.path.join(ctx.checkout, url))
    if ctx.dry_run:
        print(f"would clone {url} into {tree}", file=out)
        return True
    tree.parent.mkdir(parents=True, exist_ok=True)
    spare = Path(tempfile.mkdtemp(prefix=f".{tree.name}-", dir=tree.parent))
    code, _, err = _git_in(tree.parent, ["clone", "--quiet", "--no-checkout", url, str(spare)], timeout=PULL_TIMEOUT)
    if code:
        print(f"error: git clone failed for the serving checkout:\n{err}\n"
              f"{spare} holds what it left; remove it once read.", file=out)
        return False
    spare.rename(tree)
    print(f"cloned {url} into {tree}", file=out)
    return True


def _retire_slots(tree: Path, out) -> None:
    """Remove the A/B environments and the lock an sd:1118 tree kept, once `.venv` is a directory (sd:3009).

    `make setup` detaches a `.venv` link and builds a directory in its place,
    so an old tree moves over on its first run, and this removes what it no
    longer reads. A tree without them is left as it is.
    """
    if (tree / ".venv").is_symlink():
        return
    for name in RETIRED_SLOTS:
        slot = tree / name
        if slot.is_dir() and not slot.is_symlink():
            shutil.rmtree(slot)  # the tree's own retired environment, never a work item (sd:3009)
            print(f"removed {slot}, an environment the serving tree no longer uses", file=out)
    tree.with_name(f"{tree.name}.lock").unlink(missing_ok=True)


def cmd_serve(ctx: Context, out) -> int:
    """Serve this machine from a plain clone at this checkout's `HEAD`; `make setup` runs it.

    The operator ruled on 2026-10-08 that the serving tree is a plain clone
    nobody works in (sd:3009), and that it serves the working checkout's
    `HEAD`, not `origin/main` (sd:3111), so a pinned checkout pins the
    commands too. In the tree, `--serve` is `make setup`'s render; README
    "A dedicated serving tree" has the rollback, which skips it. In any
    other checkout it clones `origin` into the tree the first time, fetches
    this checkout's `HEAD` into it, which reaches a commit `origin` lacks,
    and detaches it there. The tree's `make setup SERVE=no` builds its
    `.venv`, and the tree's own installer renders under that `.venv`'s
    python, so it reads the `sd_db` it just built, with this run's `--home`
    and `--bin-dir`.

    A lane runs `sd-ship` from the tree, so a move under a running prepare
    changes its code between steps (sd:3273). The move holds every lane's
    runner lock, trying each once as a landing's fast-forward does; a held
    one leaves the tree where it is, and the next `make setup` moves it. It
    holds the lane root too, so a lane that starts during the move runs
    nothing; a root it cannot lock moves nothing.
    """
    tree = serving_tree(ctx.home, ctx.environ)
    if tree.resolve() == ctx.checkout.resolve():
        if not ctx.dry_run:
            _retire_slots(tree, out)
        return cmd_user(ctx, out)
    if tree.exists() and not (tree / ".git").is_dir():
        print(f"error: {tree} is not a git checkout; move it aside and run `make setup` again", file=out)
        return 1
    if not tree.exists() and not _clone_serving_tree(ctx, tree, out):
        return 1
    if ctx.dry_run:
        print(f"would detach {tree} at the HEAD of {ctx.checkout}, run `make setup` there and render", file=out)
        return 0
    lane = sibling("sd_lane")
    try:
        lanes = None if ctx.environ.get(LANES_HELD) == "1" else lane.lane_root({"HOME": str(ctx.home), **ctx.environ})
    except lane.sd_lib.ConfigError as error:
        print(f"error: {tree} not moved: cannot tell whether a lane is running from it ({error})", file=out)
        return 1
    with ExitStack() as held:
        try:
            busy = held.enter_context(lane.other_lanes_idle(lanes)) if lanes is not None else None
        except OSError as error:
            print(f"error: {tree} not moved: cannot tell whether a lane is running from it ({error})", file=out)
            return 1
        if busy:
            print(f"{tree} not moved: the {busy} lane is running from it; run `make setup` again once it is idle",
                  file=out)
            return 0
        return _move_serving_tree(ctx, tree, out)


def _move_serving_tree(ctx: Context, tree: Path, out) -> int:
    """Detach `tree` at the checkout's HEAD, run its `make setup` and render; the caller holds every lane."""
    for args in (["fetch", "--quiet", str(ctx.checkout), "HEAD"], ["checkout", "--quiet", "--detach", "FETCH_HEAD"]):
        code, _, err = _git_in(tree, args, timeout=PULL_TIMEOUT)
        if code:
            print(f"error: git {args[0]} failed in the serving tree {tree}, which cannot reach the HEAD of "
                  f"{ctx.checkout}; nothing moved:\n{err}", file=out)
            return 1
    environ = {key: value for key, value in ctx.environ.items() if key not in MAKE_VARIABLES}
    python = tree / ".venv" / "bin" / "python"
    for argv in (["make", "-C", str(tree), "setup", "SERVE=no"],
                 [str(python), str(tree / "bin" / "sd_install.py"), "--serve", *_forwarded(ctx)]):
        try:
            done = subprocess.run(argv, env=environ, capture_output=True, text=True, check=False)  # nosec B603 B607 - fixed argv
        except OSError as problem:
            print(f"error: cannot run {argv[0]} in the serving tree {tree}: {problem}", file=out)
            return 1
        print(done.stdout + done.stderr, file=out, end="")
        if done.returncode:
            print(f"error: the serving tree {tree} is at the HEAD of {ctx.checkout}, and its `make setup` failed; "
                  f"fix the cause, then run `make setup` in {tree}", file=out)
            return done.returncode
    return 0


def cmd_uninstall(ctx: Context, out) -> int:
    """Remove exactly what the receipt says we wrote, and nothing else.

    That is the renders, the hook stanzas and the command links; the link
    directory and any link the receipt never named stay.
    """
    previous = owned_entries(read_receipt(ctx.receipt))
    if not previous:
        print(f"nothing to remove (no receipt at {ctx.receipt})", file=out)
        return 0
    skipped = prune_stale(previous, set(), dry_run=ctx.dry_run)
    # Every link row is a candidate: this run produced none. A link that is no
    # longer ours joins `skipped` and is subtracted with the modified renders.
    skipped += prune_links(previous, set(), dry_run=ctx.dry_run)
    held = [
        entry.get("command") for entry in previous if entry.get("kind") == "hook"
    ]
    if held:
        remove_hook(ctx.settings, held, dry_run=ctx.dry_run)
    removed = len(previous) - len(skipped) - len(held)
    prefix = "would remove" if ctx.dry_run else "removed"
    print(f"{prefix} {removed} file(s)", file=out)
    for path, reason in skipped:
        print(f"  left in place ({reason}): {path}", file=out)
    if not ctx.dry_run:
        try:
            ctx.receipt.unlink()
        except OSError:
            pass
    print(
        "note: the global excludes line and any CLAUDE.local.md blocks are left "
        "alone; they are yours, not ours.",
        file=out,
    )
    return 0


def cmd_adopt_legacy(ctx: Context, out) -> int:
    """Reconcile the old fleet installer's renders against the new ones (M1).

    Colliding names are simply overwritten by `--user`, so this command's only
    job is the other half: deleting the renders that have no successor. Each
    deletion is digest-gated against the legacy receipt, so a file edited since
    it was installed is reported and kept.
    """
    entries = legacy_targets(ctx.home, ctx.environ)
    if not entries:
        print("no legacy receipt found; nothing to adopt", file=out)
        return 0
    surfaces = discover_surfaces(ctx.checkout)
    current = {
        str(item.path) for item in render(surfaces, ctx.homes, dry_run=True)
    }
    previous = [
        {"path": str(path), "sha256": sha, "kind": "legacy"}
        for path, sha in entries
    ]
    # Counted before pruning, because pruning is what changes it: reading the
    # disk afterwards would report the survivors as though they were the whole
    # population and turn a 112-file removal into "removed 5".
    present = [path for path, _ in entries if path.exists()]
    collisions = [path for path in present if str(path) in current]
    skipped = prune_stale(previous, current, dry_run=ctx.dry_run)
    prefix = "would remove" if ctx.dry_run else "removed"
    print(
        f"legacy: {len(entries)} recorded, {len(present)} still present, "
        f"{prefix} {len(present) - len(collisions) - len(skipped)}",
        file=out,
    )
    if collisions:
        print(
            f"  {len(collisions)} kept for --user to overwrite (same name, "
            "new content)",
            file=out,
        )
    for path, reason in skipped:
        print(f"  left in place ({reason}): {path}", file=out)
    if not ctx.dry_run and not skipped:
        # Adoption has latched: everything the receipt records is either gone
        # or a name this checkout now owns. Leaving the receipt behind would
        # make --status advise a migration that has already happened, forever.
        try:
            legacy_receipt_path(ctx.home, ctx.environ).unlink()
        except OSError as exc:
            print(
                f"  could not retire the legacy receipt ({exc.strerror or exc}); "
                "--status will keep advising --adopt-legacy",
                file=out,
            )
        else:
            print("legacy receipt retired; nothing left to reconcile", file=out)
    return 0


def cmd_repo(ctx: Context, repo: Path, out, reviewers: str | None = None) -> int:
    repo = sibling("sd_lib").main_worktree_root(repo)
    try:
        consent = repo_consent(ctx, repo, reviewers, out)
    except (OSError, sibling("sd_lib").ConfigError, sibling("sd_registry").ConsentRefusal) as error:
        print(f"error: {error}", file=out)
        return 2
    action = write_local_block(repo, dry_run=ctx.dry_run, consent=consent)
    prefix = "would have " if ctx.dry_run else ""
    print(f"{prefix}{action} the sd block in {repo / LOCAL_BLOCK_FILE}", file=out)
    return 0


# ------------------------------------------------------------------------ CLI

USAGE = """\
usage: python3 bin/sd_install.py (--user | --status | --verify | --pull | --serve
                   | --uninstall | --adopt-legacy | --repo [PATH]) [--dry-run] [--home DIR]
                   [--bin-dir DIR]

  --user           render every sd-* surface into this machine's platform homes
                   and link the bin/ commands into the link directory
  --status         report what is installed, what drifted, what legacy remains
  --verify         read-only strict receipt, source, render, PATH and help checks
  --json           with --verify, emit typed verification results
  --pull           fast-forward the serving checkout (main, clean) and re-render
  --serve          in the serving tree, render it; elsewhere, clone the tree if it is
                   missing, detach it at this checkout's HEAD and run its
                   `make setup`; `make setup` runs this last
  --uninstall      remove exactly what the receipt records having written
  --adopt-legacy   delete the old fleet installer's successor-less renders (M1)
  --repo [PATH]    write the marked block into PATH/CLAUDE.local.md (default: .)

  --reviewers NAMES
                   with --repo, the registry entries this repo consents to
                   receive its diff; the answer a prompt would have asked for

  --dry-run        print what would happen; write nothing
  --home DIR       treat DIR as the home directory (tests and scratch installs)
  --bin-dir DIR    with --user, --pull or --serve, link the bin/ commands into DIR
                   (default: the directory the last run linked into, else
                   ~/.local/bin); the installer never edits PATH
"""

MODES = ("user", "status", "verify", "pull", "serve", "uninstall", "adopt-legacy", "repo")


def main(argv: list[str], environ: dict[str, str] | None = None, out=None) -> int:
    out = sys.stdout if out is None else out
    environ = dict(os.environ if environ is None else environ)

    mode = None
    repo_arg = None
    reviewers = None
    dry_run = False
    as_json = False
    home_arg = None
    bin_dir_arg = None
    index = 0
    while index < len(argv):
        token = argv[index]
        name = token[2:] if token.startswith("--") else ""
        if name in MODES:
            if mode is not None:
                print(f"error: --{mode} and {token} are mutually exclusive", file=out)
                return 2
            mode = name
            if name == "repo" and index + 1 < len(argv) and not argv[index + 1].startswith("-"):
                index += 1
                repo_arg = argv[index]
        elif token == "--dry-run":
            dry_run = True
        elif token == "--json":
            as_json = True
        elif token == "--home":
            index += 1
            if index >= len(argv):
                print("error: --home needs a directory", file=out)
                return 2
            home_arg = argv[index]
        elif token == "--bin-dir":
            index += 1
            if index >= len(argv):
                print("error: --bin-dir needs a directory", file=out)
                return 2
            bin_dir_arg = argv[index]
        elif token == "--reviewers":
            # Taken positionally: an empty string is a real answer, nobody.
            index += 1
            if index >= len(argv):
                print("error: --reviewers needs the entry names to allow", file=out)
                return 2
            reviewers = argv[index]
        elif token in ("-h", "--help"):
            print(USAGE, file=out, end="")
            return 0
        else:
            print(f"error: unknown argument {token}\n\n{USAGE}", file=out, end="")
            return 2
        index += 1

    if mode is None:
        print(USAGE, file=out, end="")
        return 2
    if as_json and mode != "verify":
        print("error: --json requires --verify", file=out)
        return 2

    home = Path(home_arg).expanduser().resolve() if home_arg else Path(
        os.path.expanduser("~")
    )
    if home_arg:
        # `HOME` is exported for the git subprocesses, which read it themselves
        # and cannot be told a home any other way. The XDG roots used to be
        # rewritten here as well; they no longer are, because doing it at the
        # entrypoint only protected callers that came through the entrypoint --
        # and the tests, which build a Context directly, did not. `xdg_root`
        # now enforces containment wherever the roots are resolved, so this is
        # one rule in one place instead of the same rule in two.
        environ["HOME"] = str(home)

    checkout = Path(__file__).resolve().parent.parent
    bin_dir = Path(bin_dir_arg).expanduser().resolve() if bin_dir_arg else None
    ctx = Context(
        checkout=checkout, home=home, environ=environ, dry_run=dry_run, bin_dir=bin_dir,
    )
    # Checked here, before any mode runs: `--pull` fast-forwards the serving
    # checkout before it calls `cmd_user`, so a check inside the link step
    # would pull first and refuse second. On the resolved path, not the
    # lexical one: `<home>/alias/bin` with `alias -> /outside` is inside by
    # parts and writes outside. A typed flag is an intent, so it is refused
    # rather than quietly redirected the way `xdg_root` treats an inherited
    # variable. Outside a sandbox any directory is honoured.
    if bin_dir is not None and ctx.sandboxed and not _is_within(bin_dir, home.resolve()):
        print(f"error: --bin-dir {bin_dir} is outside --home {home}", file=out)
        return 2
    # The same test for the directory a flagless run reads from the receipt
    # (C-30): a receipt is a file anyone can edit, and a stale or tampered
    # `binDir` would otherwise be written to unchecked. Refused by name, and
    # `--bin-dir` is the way past it (review 1, finding 2).
    if bin_dir is None and mode in ("user", "pull", "serve") and ctx.sandboxed:
        recorded_dir = link_directory(ctx, read_receipt(ctx.receipt))
        if not _is_within(recorded_dir.resolve(), home.resolve()):
            print(
                f"error: the receipt's binDir {recorded_dir} is outside --home {home}; "
                "pass --bin-dir",
                file=out,
            )
            return 2

    if mode == "user":
        return cmd_user(ctx, out)
    if mode == "status":
        return cmd_status(ctx, out)
    if mode == "verify":
        return cmd_verify(ctx, out, as_json=as_json)
    if mode == "pull":
        return cmd_pull(ctx, out)
    if mode == "serve":
        return cmd_serve(ctx, out)
    if mode == "uninstall":
        return cmd_uninstall(ctx, out)
    if mode == "adopt-legacy":
        return cmd_adopt_legacy(ctx, out)
    return cmd_repo(ctx, Path(repo_arg or ".").resolve(), out, reviewers)


if __name__ == "__main__":  # pragma: no cover - exercised via install.py
    import sys

    raise SystemExit(main(sys.argv[1:]))
