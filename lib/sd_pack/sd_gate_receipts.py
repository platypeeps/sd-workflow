"""One passing local gate per head: a receipt the next gate at the same head reuses (sd:2041, sd:1912).

`sd-ship prepare` and the `sd-ship merge` local gate each ran the repository's
full check on the same head, so every pull request paid for it twice. Both now
run it the same way -- `sd_gate_run.check_in_worktree`, a clean detached
worktree at the exact head with the gate's environment. Prepare's pass leaves a
receipt in this machine's workflow database, and the merge gate at the same
head, with an equal binding, within `REUSE_WINDOW_SECONDS`, reads it instead of
running the check again. Prepare reads one as well (sd:1912): a pass that
`sd gate check` or an earlier prepare left at the head stands, so a head that
passed once runs no second check. The merge gate never writes one, and the
window counts from the run that passed, never from a reuse.

The binding is what this module can name about a run, and nothing weaker:

  reuse        "head", or "tree" for a declared tree key (below);
  head, tree   the exact commit the worktree held; head is None under a tree key;
  fork         under a tree key, the tree of the merge base with the base branch;
  inputs       `sd_gate_run.gate_inputs`: the head (or tree), the parsed block of the main
               checkout's untracked `CLAUDE.local.md` (sd:2854, sd:2859) and every pack `bin/` file
               (`pack_files`), so a pack upgrade reruns the check;
  scope        the `sd_check_scope` decision, with its merge base (its tree under a tree key);
  commands     the detected entrypoints and the detection source;
  tools        path and bytes of each command's executable on the gate's PATH;
  bound_tools  the bytes of each `BOUND_TOOLS` name on that PATH, which a check reaches
               through `make` or a script, and `cargo -vV` and `rustc -vV` beside a
               rustup proxy's bytes, which name no toolchain (`bound_tools`, sd:3216);
  python       the interpreter that runs `sd-check`;
  environment  every variable the check's child is given, by name and
               value: `sd_gate_run.gate_environment`'s whole output, so a
               `MAKEFLAGS` or a `CARGO_HOME` that chose what ran is bound too;
  threads      the thread counts `sd-check` sets for its checks under the
               machine's slot count (`sd_gate_slots.thread_caps`, sd:2726).
               The precheck runs on the environment as given, so both bind:
               a new slot count that changes the caps runs the check once more.
  machine      the host name of the machine that ran it (sd:2796).

The environment is bound whole because the gate forwards it whole: any
variable may choose what a check runs, and a hand-kept list of the ones that
matter would miss the next one. The cost is fewer reuses: a prepare and a
merge started from shells that differ in any variable run the check twice.

The trust boundary: inputs outside the repository are not bound. An external
makefile named by an unchanged `MAKEFILES`, a file a tool reads, a tool its
Makefile reaches through another tool, a network answer, machine state: any of
these can change between prepare and merge and the binding stays equal. The
gate never claimed them; it is a self-hosted runner, not a hermetic build. The
short same-head window is the accepted residual risk, and only a success is
ever recorded. A receipt proves that this machine's gate passed this commit
with these inputs minutes ago; it does not prove the check is deterministic.
A repository that needs more uses the explicit dependency contract,
`sd-check --record-receipt` with a declared inventory (sd:1912).

A repository whose check reads no commit history may key its receipts by tree
instead of head, as the `gate_reuse` declaration on its repo row (sd:5109;
`.github/sd-gate-reuse.json` held it before):

    sd db repo declare PATH gate_reuse \
        '{"schema_version": 1, "key": "tree", "reason": "the check reads no commit message, range or tag"}'

Two heads with one tree -- an empty commit, a reworded message, a
rebase that changed nothing -- then share one receipt: the key and the binding
name the tree and the merge base with the base branch, and `inputs` hashes the
tree in place of the head. The merge base is named by its tree, not its commit
(sd:2586, operator ruling 2026-10-04): `sd-ship lane run` gates the next item
on a predicted landing of the item ahead, and the real squash merge is another
commit with the same tree, which a check that reads no history cannot tell
apart. A run with no base keeps the head key: the merge base is what binds
the content below the branch. Without the
declaration a new head runs again, because a commit-message lint or a version
stamp from `git describe` can pass at one head and fail at the next. A
declaration that does not parse, or names another key, keeps the head key. One
the database cannot answer is unknown: the gate refuses rather than guess a key
or a runner (`sd_lib.DatabaseUnreadable`). A
tree-keyed receipt stands for `TREE_REUSE_WINDOW_SECONDS` (6 hours, ruling
D2'), long enough for a builder's pass to serve the lane's prepare and merge;
the head key keeps `REUSE_WINDOW_SECONDS`.

A receipt stored with the retired `offload_tools` and `environment_mode` fields (sd:3216) differs from
every new binding, so it runs the check once more and the pass it leaves binds `bound_tools` in their place.

Every fault here -- no library, no database, an unreadable row, a tool that
does not resolve -- means "no receipt", and the check runs. Evidence that
cannot be read never grants a pass.
"""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import json
import os
import pathlib
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import time
from contextlib import closing
from typing import Any, Mapping

import sd_check_receipts
import sd_check_scope
import sd_gate_slots
import sd_lib

KEY_PREFIX = "sd-gate-receipt:v1:"
#: How long a receipt stands: one prepare-to-merge handoff on this machine.
#: The binding cannot name inputs outside the repository -- an external
#: makefile, a tool's own files, machine state -- so a change there inside this
#: window is the accepted residual risk; a repository that needs more declares
#: the explicit `sd-check --record-receipt` contract instead (sd:1912).
REUSE_WINDOW_SECONDS = 30 * 60
#: How long a tree-keyed receipt stands (ruling D2', sd:1912): a builder's pass
#: serves the lane's later prepare and merge of the same tree and merge base.
TREE_REUSE_WINDOW_SECONDS = 6 * 60 * 60
WRITER = "sd-local-gate"
#: The repo row declaration that keys a repository's receipts by tree instead of head, as messages name it.
REUSE_DECLARATION = "the gate_reuse declaration"
REUSE_FIELDS = {"schema_version", "key", "reason"}
#: Optional in the declaration: `"tool": "tree"` says the gate runs this tree's own `bin/sd-check` (sd:2613).
TOOL_FIELD = "tool"
#: Names whose bytes a binding binds beside each command's own (sd:2879, sd:3216): what a check reaches through `make`
#: or a script, such as the `npm ci` or `uv sync` that `make check` runs. `cargo-nextest` is what `cargo nextest` runs.
BOUND_TOOLS = ("sh", "bash", "make", "python3", "git", "cc", "c++", "clang", "cargo", "cargo-nextest", "rustc", "node",
               "npm", "uv")
#: Names whose `-vV` build lines bind beside their bytes (sd:2881): a rustup proxy's bytes name no toolchain.
#: Only these two: `cargo-clippy -vV` runs clippy, and `rustdoc` and `clippy-driver` answer as `rustc` does.
VERSIONED_TOOLS = ("cargo", "rustc")
#: macOS's own folders: a tool found here binds `developer_tools` beside its bytes (sd:2936).
SYSTEM_FOLDERS = ("/bin/", "/sbin/", "/usr/bin/", "/usr/sbin/")
#: The `-vV` lines that name a compiler build; `os:` and the library lines follow the machine, not the compiler.
VERSION_KEYS = ("release", "commit-hash", "commit-date", "host", "LLVM version")


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _content_digest(path: str | pathlib.Path) -> str:
    """sha256 of the bytes at `path`; unlike `sd_check_receipts.file_digest`, not of its mode."""
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def reuse_problems(value: Any) -> list[str]:
    """Why `value` is not a tree-key declaration; empty when it is one (sd:5109).

    `sd db repo declare` refuses a value with any problem, so a row holds the
    exact shape `keyed_by_tree` accepts: the three fields, optionally `tool`.
    """
    if not isinstance(value, dict):
        return [f"{REUSE_DECLARATION} is a JSON object, not {type(value).__name__}"]
    extra, missing = sorted(set(value) - REUSE_FIELDS - {TOOL_FIELD}), sorted(REUSE_FIELDS - set(value))
    problems = [f"{REUSE_DECLARATION}: unknown key(s) {', '.join(extra)}"] if extra else []
    problems += [f"{REUSE_DECLARATION}: missing {', '.join(missing)}"] if missing else []
    if problems:
        return problems
    if value["schema_version"] != 1 or isinstance(value["schema_version"], bool):
        problems.append(f"{REUSE_DECLARATION}: schema_version must be 1")
    if value["key"] != "tree":
        problems.append(f"{REUSE_DECLARATION}: key must be tree")
    if not isinstance(value["reason"], str) or not value["reason"].strip():
        problems.append(f"{REUSE_DECLARATION}: reason must say why the check reads no history")
    if TOOL_FIELD in value and value[TOOL_FIELD] != "tree":
        problems.append(f"{REUSE_DECLARATION}: tool, when given, must be tree")
    return problems


def keyed_by_tree(tree: pathlib.Path) -> bool:
    """True when `tree`'s repository declares, as its `gate_reuse` declaration, that its check reads no commit history.

    No declaration, or one short of exactly that shape, keeps the head key. A
    database that does not answer raises `sd_lib.DatabaseUnreadable`: unknown
    is neither key, and the caller refuses rather than reuse or record.
    """
    value = sd_lib.repo_declaration(tree, "gate_reuse")
    return value is not None and not reuse_problems(value)


def gates_itself(root: pathlib.Path, tree: pathlib.Path, pack: pathlib.Path) -> bool:
    """True when the run in `tree` is the pack gating itself (sd:2613), so the gate runs and binds the tree's own code.

    The repository must declare the tree key with `"tool": "tree"`, `tree` must carry `bin/sd-check`, and
    `pack`, the running pack's `bin/`, must belong to `root`'s repository. A foreign repository's field is
    ignored: its gate keeps running, and binding, the checkout's pack. Raises as `keyed_by_tree` does.
    """
    value = sd_lib.repo_declaration(tree, "gate_reuse")
    if not (value is not None and not reuse_problems(value) and value.get(TOOL_FIELD) == "tree"
            and (tree / "bin" / "sd-check").is_file()):
        return False
    common = ["rev-parse", "--path-format=absolute", "--git-common-dir"]
    mine = sd_lib.git_output(common, pack)
    theirs = sd_lib.git_output(common, root)
    if not mine or not theirs:
        return False
    return pathlib.Path(mine).resolve() == pathlib.Path(theirs).resolve()


def tree_key(tree: pathlib.Path, base: str | None) -> tuple[str, str] | tuple[None, None]:
    """`(tree id, the merge base's tree id)` for a run in `tree` under a tree key, or `(None, None)` for the head key.

    The tree key needs a `base`: the merge base binds the content below the
    branch, which a docs-only scope diffs against. Its tree, not its commit,
    binds it (sd:2586), as the declaration says the check reads no history.
    """
    if base is None or not keyed_by_tree(tree):
        return None, None
    content = sd_lib.git_output(["rev-parse", "HEAD^{tree}"], tree)
    fork = fork_tree(tree, sd_lib.git_output(["merge-base", base, "HEAD"], tree))
    return (content, fork) if content and fork else (None, None)


def fork_tree(tree: pathlib.Path, fork: str | None) -> str | None:
    """The tree of the merge base `fork`, or None without one."""
    return sd_lib.git_output(["rev-parse", "--verify", "--quiet", f"{fork}^{{tree}}"], tree) if fork else None


def receipt_key(root: pathlib.Path, head: str, tree: str | None = None) -> str:
    """One key per repository and head, or per repository and `tree` under a tree key.

    Every worktree of one repository shares its git directory.
    """
    common = str(pathlib.Path(sd_lib.git_output(["rev-parse", "--path-format=absolute", "--git-common-dir"], root)
                              or str(root)).resolve())
    return KEY_PREFIX + _digest([common, head] if tree is None else [common, "tree", tree])


def gate_binding(tree: pathlib.Path, head: str, inputs: str, base: str | None, env: Mapping[str, str],
                 fork: str | None = None) -> dict[str, Any] | None:
    """What a run in `tree` would be bound to, or None when something in it cannot be named.

    `fork` is the merge base's tree under a tree key (`tree_key`); the binding then names it in place of
    `head`, and names the scope's merge base by its tree too. It is the union of `tree_binding`, the
    pack code over the tree, and `machine_binding`, this machine's tools, interpreter and environment,
    plus `bound_tools`: a tool behind `make`, or the toolchain behind a rustup proxy, moves the binding
    when it changes (sd:2921, sd:3216).
    """
    part = tree_binding(tree, head, inputs, base, fork)
    if part is None:
        return None
    try:
        return {**part, **machine_binding(tree, binding_commands(part), env), "bound_tools": bound_tools(env, tree)}
    except Exception:  # an input that cannot be named binds nothing; the check runs
        return None


def tree_binding(tree: pathlib.Path, head: str, inputs: str, base: str | None,
                 fork: str | None = None) -> dict[str, Any] | None:
    """The tree half of `gate_binding`: pack code over the tree, no tool resolved; None as there."""
    try:
        detection = sd_lib.detect_entrypoints(tree)
        scope = sd_check_scope.decide(tree, base, detection)
        part = {"schema": 2, "reuse": "tree" if fork else "head", "head": None if fork else head, "fork": fork,
                "tree": sd_lib.git_output(["rev-parse", "HEAD^{tree}"], tree),
                # sd:11313: a `--base` run may narrow behind the nightly full run, so its pass stands only while that does
                **({"nightly": nightly_pass(tree)} if base is not None else {}),
                # sd:11313 review: a scoped run reads the range's commits, not only its tree; an edit
                # made and reverted in the range widens a fresh gate, so it moves the binding too
                **({"range": _range_digest(tree, scope.fork)} if base is not None and scope.fork else {}),
                "inputs": inputs, "scope": {"mode": scope.mode, "fork": fork_tree(tree, scope.fork) if fork else scope.fork,
                                             "command": list(scope.command),
                                             **({"tools": list(scope.tools)} if scope.tools is not None else {})},
                "detection": {"source": detection.source, "commands": detection.commands},
                # sd:6882: the policy's test recipe; which env names are set binds in `machine_binding`'s env digest
                "recipe": sd_lib.sibling("sd_repo_policy", "sd_repo_policy.py").recipe_digest(
                    sd_lib.repo_declaration(tree, "policy"), {})}
    except Exception:  # an input that cannot be named binds nothing; the check runs
        return None
    return part if binding_commands(part) else None


def _range_digest(tree: pathlib.Path, fork: str) -> str:
    """The digest of every path the range from `fork` touches; raises when git cannot say."""
    paths = sd_check_scope.range_paths(tree, fork)
    if paths is None:
        raise ValueError("the range's paths cannot be read")
    return _digest(paths)


#: The nightly full run's record in the git common directory and how long its pass backs a narrowed gate;
#: `.github/scripts/nightly-full-run.py` writes it and holds the same rule (`fresh`), pinned equal by a test.
NIGHTLY_RECORD, NIGHTLY_FRESH_SECONDS, NIGHTLY_SKEW_SECONDS = "sd-nightly-full-run.json", 48 * 3600, 300


def nightly_pass(tree: pathlib.Path, now: float | None = None) -> bool:
    """Whether the clone's nightly full run last passed within the window; no record, or an unreadable one, is no pass."""
    common = sd_lib.git_output(["rev-parse", "--path-format=absolute", "--git-common-dir"], tree)
    try:
        record = json.loads((pathlib.Path(common or "") / NIGHTLY_RECORD).read_text(encoding="utf-8")) if common else None
    except (OSError, ValueError):
        return False
    ended = record.get("ended") if isinstance(record, dict) else None
    if not isinstance(record, dict) or record.get("verdict") != "pass" or not isinstance(ended, int) or isinstance(ended, bool):
        return False
    now = time.time() if now is None else now
    return now - NIGHTLY_FRESH_SECONDS <= ended <= now + NIGHTLY_SKEW_SECONDS


def binding_commands(part: Mapping[str, Any]) -> list[list[str]]:
    """The argv of each command a binding's run executes: the docs command alone in a docs-only scope."""
    if part["scope"]["mode"] == sd_check_scope.DOCS_ONLY:
        return [list(part["scope"]["command"])]
    return [list(argv) for argv in part["detection"]["commands"].values()]


def machine_binding(tree: pathlib.Path, commands: list[list[str]], env: Mapping[str, str]) -> dict[str, Any]:
    """`tools`, `python`, `environment_sha256`, `threads` and `machine`: this machine's half of `gate_binding`; raises when a tool does not resolve.

    `machine` is the host name: a machine that shares the database writes receipts under the same key
    when its login and checkout path match, and no machine reuses another's (sd:2796).
    """
    tools = [sd_check_receipts.tool_identity(argv[0], env, tree) for argv in commands]
    for tool in tools:  # the worktree is temporary; name a tool inside it by its place there
        path = pathlib.Path(tool["path"])
        if path.is_relative_to(tree.resolve()):
            tool["path"] = "tree:" + str(path.relative_to(tree.resolve()))
    python = pathlib.Path(sys.executable).resolve()
    return {"tools": tools, "python": {"path": str(python), "version": sys.version,
                                       "sha256": sd_check_receipts.file_digest(python)},
            "environment_sha256": _digest(dict(env)), "threads": sd_gate_slots.thread_caps(env),
            "machine": socket.gethostname()}


def bound_tools(environment: Mapping[str, str], tree: pathlib.Path) -> dict[str, str | None]:
    """The digest of each `BOUND_TOOLS` name on `environment`'s `PATH`, or None for one that does not resolve.

    A file in `SYSTEM_FOLDERS` binds `developer_tools` beside its bytes, since a `/usr/bin/cc` shim is the same
    bytes under every Command Line Tools version. A `VERSIONED_TOOLS` name binds `tool_version` in `tree`, the
    check's worktree, where it answers; one that answers nothing binds its bytes alone.
    """
    search = environment.get("PATH", "")
    tools: dict[str, str | None] = {}
    for name in BOUND_TOOLS:
        found = shutil.which(name, path=search)
        if not found:
            tools[name] = None
            continue
        digest = _content_digest(found)
        if name in VERSIONED_TOOLS:
            extra = tool_version(found, environment, tree)
        elif os.path.realpath(found).startswith(SYSTEM_FOLDERS):
            extra = developer_tools(environment)
        else:
            extra = None
        tools[name] = f"{digest} {hashlib.sha256(extra.encode()).hexdigest()}" if extra is not None else digest
    return tools


def developer_tools(environment: Mapping[str, str]) -> str:
    """The developer tools `xcrun` runs, `DEVELOPER_DIR` first: what a system file binds beside its bytes (sd:2936)."""
    return developer_version(environment.get("DEVELOPER_DIR") or "")


@functools.cache
def developer_version(developer: str) -> str:
    """`developer_tools` for one developer folder, asked once per process; a part that does not answer reads `unknown`.

    Each command is named by its absolute path: a gate's `PATH` (a fixture's `/bin:/usr/bin`, a launchd lane's) must
    not decide whether `pkgutil` in `/usr/sbin` answers, or two gates on one machine bind two versions. Off macOS a
    system compiler is the file itself, not a shim, so its bytes suffice and this is empty.
    """
    if sys.platform != "darwin":
        return ""
    developer = os.path.normpath(developer or system_answer(["/usr/bin/xcode-select", "-p"]))
    # An Xcode developer folder is `Xcode.app/Contents/Developer`, beside the app's `version.plist`;
    # `DEVELOPER_DIR` may also name the app itself, as `xcode-select -s` takes it.
    plist = (pathlib.Path(developer, "Contents") if developer.endswith(".app") else pathlib.Path(developer).parent)
    try:
        with open(plist / "version.plist", "rb") as stream:
            plist = plistlib.load(stream)
        return f"Xcode {plist.get('CFBundleShortVersionString')} ({plist.get('ProductBuildVersion')})"
    except (OSError, ValueError):
        clt = system_answer(["/usr/sbin/pkgutil", "--pkg-info=com.apple.pkg.CLTools_Executables"])
        return "CLT " + next((line.split(":", 1)[1].strip() for line in clt.splitlines() if line.startswith("version:")),
                             "unknown")


def system_answer(argv: list[str]) -> str:
    """`argv`'s stripped output, or `unknown` when it fails."""
    try:
        result = subprocess.run(argv, text=True, capture_output=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else "unknown"


def tool_version(found: str, environment: Mapping[str, str], tree: pathlib.Path) -> str | None:
    """The first line and `VERSION_KEYS` lines of `found -vV`, run as the gate runs it; None when it fails (sd:2881).

    It runs the `PATH` tool in `tree` under the gate's `environment`, so a wrapper's settings and the tree's
    `rust-toolchain.toml` choose the toolchain as they do for the check; `RUSTUP_AUTO_INSTALL=0` installs nothing.
    This catches accidental toolchain drift, such as a `rustup default` change or a Homebrew `cargo` ahead of the
    proxy on `PATH`; it does not defend against a wrapper built to lie. One commit-hash is one compiler source.
    """
    try:
        result = subprocess.run([found, "-vV"], cwd=tree, env={**environment, "RUSTUP_AUTO_INSTALL": "0"}, text=True,
                                capture_output=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    lines = result.stdout.splitlines()
    if result.returncode != 0 or not lines:
        return None
    return "\n".join([lines[0], *(line for line in lines[1:] if line.split(":", 1)[0] in VERSION_KEYS)])


def gate_path(search: str, root: pathlib.Path | None) -> list[str]:
    """`search`'s absolute entries, each resolved, that name a folder outside `root` and no venv `bin`.

    `sd_gate_run.gate_environment` cuts every gate's `PATH` to these.
    """
    top = root.resolve() if root is not None else None
    resolved = [pathlib.Path(entry).resolve() for entry in search.split(os.pathsep) if entry and os.path.isabs(entry)]
    return [str(path) for path in resolved if path.is_dir() and not (top and path.is_relative_to(top))
            and not (path.parent / "pyvenv.cfg").is_file()]


@dataclasses.dataclass(frozen=True)
class Worktree:
    """A gate's worktree `tree` of `head` in `root`, and what keys and binds its receipts.

    `content` and `fork` are `tree_key`'s answer, `own` is `gates_itself`'s, `inputs` is `gate_inputs`'s,
    and `environment` is the gate's own (`sd_gate_run.gate_environment`).
    """

    root: pathlib.Path
    tree: pathlib.Path
    head: str
    base: str | None
    environment: Mapping[str, str]
    content: str | None
    fork: str | None
    own: bool
    inputs: str


def pack_files(folder: pathlib.Path) -> list[pathlib.Path]:
    """The pack `bin/` files in `folder` a run depends on, and the helper modules in `lib/sd_pack/` beside it
    (sd:11310); `gate_inputs` hashes these."""
    found = [*folder.iterdir(), *(folder.parent / "lib" / "sd_pack").glob("*.py")]
    return [path for path in sorted(found) if path.is_file() and (path.suffix == ".py" or path.name.startswith("sd-"))]


def served_hub(database: pathlib.Path | None) -> str | None:
    """The hub serving `database` to this satellite as `host:port`, or None on the hub or with an older `sd_db`.

    Raises what `served_by` raises, such as on a malformed hub configuration.
    """
    served_by = getattr(getattr(sd_lib.import_sd_db().module, "database", None), "served_by", None)
    return served_by(database) if served_by is not None and database is not None else None


def from_receipts(database: pathlib.Path | None, gated: Worktree, identity: dict[str, Any] | None, *,
                  reuse: bool) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """`(answer, None)` when this machine's receipt answers `check_in_worktree` instead of a run, else `(None, miss)`: why none stood (sd:2602)."""
    import sd_gate_run  # noqa: PLC0415 -- it imports this module

    key = receipt_key(gated.root, gated.head, gated.content)
    found, miss = examine(database, key, identity) if reuse and database else (None, None)
    if found is None:
        return None, miss
    reading = dict(found["reading"], summary=f"{found['reading']['summary']} (reused)"[:sd_gate_run.DESCRIPTION_LIMIT],
                   reused={"revision": found["revision"], "recorded_at": found["recorded_at"],
                           "age_seconds": found["age_seconds"], "head": found["head"]})
    return reading, None


def record_gate_pass(database: pathlib.Path, gated: Worktree, identity: dict[str, Any], reading: dict[str, Any]) -> None:
    """Record a pass at the head it ran on, unless the binding moved.

    A hub that moved to another schema during the run refuses the rows the binding reads (sd:16630). With the
    inputs unmoved the binding from before stands then: the write below meets the same refusal, so the pass is
    only handed over (`hand_over`), and the prepare that takes it compares every field with its own binding.
    """
    import sd_gate_run  # noqa: PLC0415 -- it imports this module

    inputs = sd_gate_run.gate_inputs(gated.root, gated.head, gated.content, gated.own)
    after = gate_binding(gated.tree, gated.head, inputs, gated.base, gated.environment, gated.fork)
    if after is None and inputs == identity["inputs"] and build_refusal(database):
        after = identity
    key = receipt_key(gated.root, gated.head, gated.content)
    record_unless_moved(database, key, identity, after, reading, gated.head)


def record_unless_moved(database: pathlib.Path, key: str, identity: Mapping[str, Any], after: Mapping[str, Any] | None,
                        reading: dict[str, Any], head: str) -> None:
    """Record `reading`'s pass when the binding held from before the run (`identity`) to after it (`after`).

    Otherwise `reading["receipt_skipped"]` names what moved (sd:2612), so a
    pass that leaves no receipt says why; a failed write sets `receipt_error`.
    """
    scope = (reading["report"] or {}).get("scope") or {}
    moved = [name for name in identity if after.get(name) != identity[name]] if after else ["the binding"]
    moved += ["scope mode"] if scope.get("mode") != identity["scope"]["mode"] else []
    # The child reads the check_scope declaration itself (sd:5109): a row changed and changed back during the
    # run leaves an equal binding, so the command the child ran must be the one the binding names.
    moved += ["scope command"] if list(scope.get("command") or []) != list(identity["scope"]["command"]) else []
    if moved:
        reading["receipt_skipped"] = "moved during the run: " + ", ".join(moved)
        return
    try:
        reading["receipt_revision"] = record_pass(database, key, identity, reading, head)
    except Exception as error:  # the pass stands; only its reuse is lost
        reading["receipt_error"] = str(error)


def _connect(database: pathlib.Path | None, *, write: bool, check_build: bool = False) -> Any:
    imported = sd_lib.import_sd_db()
    if imported.module is None:
        raise LookupError(imported.problem or "no sd_db library")
    if check_build:
        return imported.module.connect(database, write=write, check_build=True)
    return imported.module.connect(database, write=write)


def build_refusal(database: pathlib.Path) -> str | None:
    """The hub's refusal of this process's `sd_db` build on a strict read of `database`, or None.

    `sd gate check` asks before any work (`sd_main_gate.build_first`), and `record_gate_pass` when the binding
    after a run does not read. Only a build fault is one: any other fault the gate's own reads and
    writes meet as they did, so a hub that is down still leaves a gate that ran.
    """
    import sd_ship_workflow  # noqa: PLC0415 -- the fault names; read without importing sd_db
    try:
        _connect(database, write=False, check_build=True).close()
    except Exception as error:  # noqa: BLE001 -- only a build fault stops the gate here
        if sd_ship_workflow.is_hub_fault(error, sd_ship_workflow.BUILD_FAULTS):
            return f"{type(error).__name__}: {error}"[:400]
    return None


def lookup(database: pathlib.Path, key: str, identity: Mapping[str, Any], now: float | None = None) -> dict[str, Any] | None:
    """The recorded success for `identity`, or None: absent, foreign, stale, older than the limit, or unreadable."""
    return examine(database, key, identity, now)[0]


def examine(database: pathlib.Path, key: str, identity: Mapping[str, Any] | None,
            now: float | None = None) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """`(found, None)` for a reusable success, else `(None, miss)` naming why (sd:2602).

    A merge gate that ran in full said nothing of why, so a binding that moved
    between prepare and merge read as a gate that never reuses. `miss` is
    `{"reason": ...}`: `no-receipt`, `failed`, `binding` with the top-level
    binding `fields` that differ, `expired` with the age and the window,
    `unbound` when `gate_binding` could not name the run, or `unreadable`.
    """
    if identity is None:
        return None, {"reason": "unbound"}
    try:
        with closing(_connect(database, write=False)) as connection:
            from sd_db import ship  # noqa: PLC0415
            revision, row = ship.read(connection, key)
        age = (time.time() if now is None else now) - float(row.get("recorded_at", "nan"))
        reading, stored = row.get("reading"), row.get("binding")
        window = TREE_REUSE_WINDOW_SECONDS if identity.get("reuse") == "tree" else REUSE_WINDOW_SECONDS
        if row.get("writer") != WRITER:
            return None, {"reason": "no-receipt"}
        if not isinstance(reading, dict) or reading.get("status") != "success":
            return None, {"reason": "failed"}
        if stored != identity:
            stored = stored if isinstance(stored, dict) else {}
            return None, {"reason": "binding", "fields": sorted(name for name in set(stored) | set(identity)
                                                                if stored.get(name) != identity.get(name))}
        if not 0 <= age <= window:
            return None, {"reason": "expired", "age_seconds": round(age), "window_seconds": window}
        return {"reading": reading, "revision": revision, "recorded_at": row["recorded_at"], "age_seconds": round(age),
                "head": row.get("head")}, None
    except Exception as error:
        return None, {"reason": "unreadable", "error": str(error)[:200]}


def record_pass(database: pathlib.Path, key: str, identity: Mapping[str, Any], reading: Mapping[str, Any],
                head: str | None = None, now: float | None = None) -> int:
    """Store a success under `key`; anything but a success is refused, and raises.

    `head` is the commit that passed, kept for provenance: under a tree key the binding does not name it.
    """
    if reading.get("status") != "success":
        raise ValueError("only a passing gate run leaves a receipt")
    with closing(_connect(database, write=True)) as connection:
        from sd_db import ship  # noqa: PLC0415
        revision, _ = ship.read(connection, key)
        return int(ship.save(connection, key, revision, {
            "writer": WRITER, "binding": dict(identity), "reading": dict(reading), "head": head,
            "recorded_at": time.time() if now is None else now}))


# ------------------------------------------------- build-fault hand-over (sd:11885)
#: The folder in a repository's lane folder a gate pass is handed over in, one file per head.
HANDOVER_FOLDER = "gate-handover"
#: The pass this process's last gate left, held until a build fault hands it over: `hand_over`.
_held: dict[str, Any] | None = None


def handover_binding(gated: Worktree, identity: Mapping[str, Any]) -> dict[str, Any]:
    """`identity` without the pack code: a satellite's follow moves only that (ruling on note #107172)."""
    import sd_gate_run  # noqa: PLC0415 -- it imports this module

    return {**identity, "inputs": sd_gate_run.gate_inputs(gated.root, gated.head, gated.content, True)}


def commit_name(head: str) -> bool:
    """Whether `head` is a full commit id, the only name a hand-over file takes: no path part reaches it."""
    return bool(re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head))


def base_commit(gated: Worktree) -> str | None:
    """The commit `gated.base` names now, or None for no base or one git cannot read."""
    return sd_lib.git_output(["rev-parse", "--verify", "--quiet", f"{gated.base}^{{commit}}"], gated.root) if gated.base else None


def reusable(reading: Mapping[str, Any]) -> bool:
    """Whether `reading` is a pass its receipt would stand for: a success no moved binding skipped.

    `record_unless_moved` sets `receipt_skipped` when the binding, scope mode or scope command moved
    during the run; such a pass is handed over no more than recorded (review of sd:11885). A failed
    receipt write (`receipt_error`) does not stop it: that is the build fault the hand-over is for.
    """
    return reading.get("status") == "success" and "receipt_skipped" not in reading


def hold(folder: pathlib.Path | None, gated: Worktree, identity: Mapping[str, Any] | None,
         reading: Mapping[str, Any]) -> None:
    """Keep a pass for `hand_over`; a gate with no folder, no binding or no base keeps none."""
    global _held
    base = base_commit(gated) if folder is not None and identity is not None else None
    if base and identity is not None and folder is not None and reusable(reading) and commit_name(gated.head):
        # A reused pass keeps the time it first passed, so a second hand-over cannot renew its window (sd:11885).
        since = (reading.get("reused") or {}).get("recorded_at")
        _held = {"folder": str(folder), "head": gated.head, "base_commit": base, "since": since,
                 "binding": handover_binding(gated, identity),
                 "reading": {key: value for key, value in reading.items() if key not in ("reused", "reuse_miss")}}


def hand_over(now: float | None = None) -> pathlib.Path | None:
    """Write the held pass to its lane folder as `<head>.json`; the path, or None when none is held.

    `sd-ship` calls it when a build fault ends the verb (sd:11885): the pass
    would be lost with the process, and the follow that clears the fault moves
    the pack code its receipt binds. Raises `OSError` when the write fails.
    """
    global _held
    held, _held = _held, None
    if held is None:
        return None
    folder = pathlib.Path(held.pop("folder"))
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{held['head']}.json"
    temporary = folder / f".{path.name}.{os.getpid()}.tmp"
    since = held.pop("since", None)
    try:
        recorded = float(since)
    except (TypeError, ValueError):
        recorded = time.time() if now is None else now
    temporary.write_text(json.dumps({**held, "recorded_at": recorded}), encoding="utf-8")
    os.replace(temporary, path)  # a reader sees the whole file or none
    return path


def standing_pass(database: pathlib.Path | None, folder: pathlib.Path | None, gated: Worktree,
                  identity: dict[str, Any] | None, *,
                  reuse: bool) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | None]:
    """`(answer, miss, refused)`: a receipt's pass, else a handed-over one in `folder`, held again for `hand_over`.

    `miss` is `from_receipts`' reason no receipt stood; `refused` is `take_over`'s for a file that did not answer.
    """
    answer, miss = from_receipts(database, gated, identity, reuse=reuse)
    refused = None
    if answer is None and folder is not None and reuse:
        answer, refused = take_over(folder, gated, identity)
    if answer is not None:
        hold(folder, gated, identity, answer)
    return answer, miss, refused


def take_over(folder: pathlib.Path, gated: Worktree, identity: Mapping[str, Any] | None,
              now: float | None = None) -> tuple[dict[str, Any] | None, str | None]:
    """`(reading, None)` when a handed-over pass answers this gate, else `(None, why)`; `why` is None for no file.

    The file is claimed by a rename before it is read, so it answers one gate
    at most, and it is removed whatever it held. It answers only at the same
    head, with main at the same commit and the binding equal but for the pack
    code, within `REUSE_WINDOW_SECONDS`.
    """
    if not commit_name(gated.head):
        return None, None
    path = folder / f"{gated.head}.json"
    claimed = folder / f".{path.name}.{os.getpid()}.claimed"
    try:
        os.rename(path, claimed)  # renames a link itself; nothing outside the folder moves
    except FileNotFoundError:
        return None, None
    except OSError as error:
        return None, f"the hand-over could not be claimed: {error}"
    try:
        if claimed.is_symlink() or not claimed.is_file():
            return None, "the hand-over is not a plain file"
        record = json.loads(claimed.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return None, f"the hand-over does not read: {error}"[:200]
    finally:
        claimed.unlink(missing_ok=True)
    return _answer(record, gated, identity, time.time() if now is None else now)


def _answer(record: Any, gated: Worktree, identity: Mapping[str, Any] | None,
            now: float) -> tuple[dict[str, Any] | None, str | None]:
    """`take_over`'s checks over a record that read."""
    if not isinstance(record, dict) or not isinstance(record.get("reading"), dict):
        return None, "the hand-over is not a gate pass"
    reading, recorded = record["reading"], record.get("recorded_at")
    if not reusable(reading) or record.get("head") != gated.head:
        return None, "the hand-over is not a pass at this head"
    if record.get("base_commit") != base_commit(gated):
        return None, "main moved since the hand-over"
    if identity is None or record.get("binding") != json.loads(json.dumps(handover_binding(gated, identity))):
        return None, "the binding moved since the hand-over"
    if not isinstance(recorded, (int, float)) or isinstance(recorded, bool) or not 0 <= now - recorded <= REUSE_WINDOW_SECONDS:
        return None, "the hand-over expired"
    import sd_gate_run  # noqa: PLC0415 -- it imports this module

    summary = f"{reading.get('summary')} (handed over)"[:sd_gate_run.DESCRIPTION_LIMIT]
    return {**reading, "summary": summary, "reused": {"handover": True, "recorded_at": recorded,
                                                       "age_seconds": round(now - recorded), "head": gated.head}}, None
