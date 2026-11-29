"""Opt-in local check receipts. Dependency declarations are not sandbox enforcement."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import closing
from typing import Any, Collection, Iterator, Mapping

import sd_lib

CONTRACT = ".github/sd-check-reuse.json"
FIELDS = {"schema_version", "complete", "network", "dependencies", "tools", "environment"}
#: A refusal shows the smallest valid declaration (sd:1560); the sd-check skill's receipts reference explains each key.
EXAMPLE = '{"schema_version": 1, "complete": true, "network": "none", "dependencies": ["src"], "tools": ["make"], "environment": []}'
#: Optional: exact tracked files under a declared root that the secret-name filter admits (sd:2325).
EXCEPTIONS = "secret_name_exceptions"
#: Optional: ignored folders the check builds, each to its variable or null; never bound, never reused (sd:2327).
OUTPUTS = "build_outputs"
#: The check runs with these, but they are not digested: they drift inside one
#: session, and the tools and toolchains they select are bound by bytes (sd:2326).
BASE_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR")
#: An undeclared LANG or LC_ALL is set to this, so the locale cannot vary between runs; the binding records it (sd:2386).
LOCALE = "C.UTF-8"
SECRET = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|COOKIE|AUTH", re.I)
BIN = pathlib.Path(__file__).resolve().parent


class Unavailable(ValueError):
    """The available evidence cannot establish reusable check identity."""


def receipt_digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def file_digest(path: pathlib.Path) -> str:
    hasher = hashlib.sha256()
    hasher.update(str(path.stat().st_mode).encode())
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(block)
    return hasher.hexdigest()


def declaration_needed(why: str) -> Unavailable:
    return Unavailable(f"{why}: track {CONTRACT}, for example {EXAMPLE}")


def reuse_contract(root: pathlib.Path) -> dict[str, Any]:
    if not (root / CONTRACT).is_file():
        raise declaration_needed("reuse requires a dependency declaration")
    value = json.loads((root / CONTRACT).read_text(encoding="utf-8"))
    if (not isinstance(value, dict) or set(value) - {EXCEPTIONS, OUTPUTS} != FIELDS or type(value["schema_version"]) is not int
            or value["schema_version"] != 1 or value["complete"] is not True or value["network"] != "none"):
        raise declaration_needed("reuse requires a complete local-only dependency declaration")
    value.setdefault(EXCEPTIONS, [])
    for name in ("dependencies", "tools", "environment", EXCEPTIONS):
        entries = value[name]
        if not isinstance(entries, list) or any(not isinstance(v, str) or not v for v in entries) or len(set(entries)) != len(entries):
            raise Unavailable(f"invalid reuse {name}")
    if any(not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name) or SECRET.search(name) for name in value["environment"]):
        raise Unavailable("receipt environments cannot declare credential variables")
    value.setdefault(OUTPUTS, {})
    return value


def receipt_environment(value: Mapping[str, Any], env: Mapping[str, str]) -> dict[str, str]:
    """Checks recorded for reuse run only with this declared environment, under `LOCALE` unless it declares its own."""
    controlled = {key: env[key] for key in (*BASE_ENV, *value["environment"]) if key in env}
    return {**controlled, **{key: LOCALE for key in ("LANG", "LC_ALL") if key not in value["environment"]}}


def recipe_values(root: pathlib.Path, recipe: Mapping[str, object], env: Mapping[str, str]) -> dict[str, str]:
    """The recipe's `env` names `env` leaves unset or empty, valued from the local block (sd:11125).

    A lane host or builder takes a machine-local value, such as a term list
    path, from `CLAUDE.local.md`: no launchd job or dispatcher exports it.
    Only names the recipe lists, matched exactly; a set variable wins.
    sd-check runs with these and `check_binding` binds them, so a reader
    whose shell lacks them reads the same binding as the writer.
    """
    names = recipe.get("env")
    if not isinstance(names, list):
        return {}
    block = sd_lib.local_block(root)
    return {name: block[name] for name in names
            if isinstance(name, str) and not env.get(name) and block.get(name)}


def environment_digest(value: Mapping[str, Any], env: Mapping[str, str]) -> str:
    """The declared variables only; a base variable is bound when the declaration names it."""
    return receipt_digest({key: env[key] for key in value["environment"] if key in env})


def secret_name_exceptions(root: pathlib.Path, value: Mapping[str, Any]) -> set[str]:
    """The declaration's exact paths, each a tracked regular file under a declared root."""
    allowed = set()
    for name in value.get(EXCEPTIONS, []):
        path = root / name
        if (not plain_path(name)
                or not any(name == dependency or name.startswith(dependency.rstrip("/") + "/") for dependency in value["dependencies"])
                or path.is_symlink() or not path.is_file() or path.resolve() != path
                or sd_lib.git_output(["ls-files", "--error-unmatch", "--", name], root) != name):
            raise Unavailable(f"unsupported secret-name exception: {name}")
        allowed.add(name)
    return allowed


def output_variables(value: Mapping[str, Any]) -> dict[str, str | None]:
    """Each build output's variable: distinct, a plain name, never declared, base or secret-looking."""
    outputs = value[OUTPUTS]
    variables = [v for v in outputs.values() if v is not None] if isinstance(outputs, dict) else []
    if (not isinstance(outputs, dict) or len(set(variables)) != len(variables)
            or any(not isinstance(v, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", v) or SECRET.search(v)
                   or v in (*BASE_ENV, *value["environment"]) for v in variables)):
        raise Unavailable(f"invalid reuse {OUTPUTS}")
    return dict(outputs)


def plain_path(name: str) -> bool:
    """A normalised repository-relative path with no pattern, `.`, `..` or `.git` part."""
    relative = pathlib.PurePosixPath(name)
    return (bool(name) and not relative.is_absolute() and relative.as_posix() == name
            and not any(part in ("..", ".", ".git") for part in relative.parts) and not any(c in name for c in "*?["))


def build_outputs(root: pathlib.Path, value: Mapping[str, Any]) -> dict[str, str | None]:
    """The declared build outputs: ignored folders that hold no tracked file and share nothing with a dependency."""
    outputs = output_variables(value)
    declared = [name.rstrip("/") for name in (*value["dependencies"], *value[EXCEPTIONS])]
    for name in outputs:
        if (not plain_path(name) or (root / name).is_symlink()
                or any(other == name or other.startswith(name + "/") or name.startswith(other + "/") for other in declared)
                # ls-files-form: plain -- empty output is the claim: no tracked file under the build output
                or sd_lib.git_output(["ls-files", "--", name], root) != ""):
            raise Unavailable(f"unsupported build output: {name}")
    return outputs


@contextlib.contextmanager
def build_output_environment(root: pathlib.Path, value: Mapping[str, Any], env: Mapping[str, str]) -> Iterator[dict[str, str]]:
    """The recorded run's environment: each build output's variable names a fresh, empty folder, removed after.

    The operator's own folder is never deleted or moved. An output with no
    variable cannot be redirected, so recording refuses while it exists.
    """
    outputs = build_outputs(root.resolve(), value)
    for name, variable in outputs.items():
        if variable is None and os.path.lexists(root / name):
            raise Unavailable(f"build output {name} exists and names no variable; remove it before recording")
    with contextlib.ExitStack() as folders:
        yield {**env, **{variable: folders.enter_context(tempfile.TemporaryDirectory(
            prefix="sd-check-build-", dir=env.get("TMPDIR") or None, ignore_cleanup_errors=True))
            for variable in filter(None, outputs.values())}}


def dependency_files(root: pathlib.Path, names: list[str], allowed: Collection[str] = ()) -> dict[str, str]:
    files = {}
    for name in names:
        relative = pathlib.Path(name)
        path = root / relative
        if (relative.is_absolute() or ".." in relative.parts or path.resolve() != path
                or not path.exists() or ".git" in relative.parts or (SECRET.search(relative.name) and name not in allowed)):
            raise Unavailable(f"unsupported dependency path: {name}")
        entries = [path, *sorted(path.rglob("*"))] if path.is_dir() else [path]
        for entry in entries:
            exempt = entry.is_file() and str(entry.relative_to(root)) in allowed
            if (entry.is_symlink() or (SECRET.search(entry.name) and not exempt) or entry.name == ".git"
                    or not (entry.is_file() or entry.is_dir())):
                raise Unavailable(f"unsupported dependency entry: {entry.relative_to(root)}")
            if entry.is_file():
                files[str(entry.relative_to(root))] = file_digest(entry)
            else:
                files[str(entry.relative_to(root)) + "/"] = f"directory:{entry.stat().st_mode}"
    return files


def tool_identity(name: str, env: Mapping[str, str], root: pathlib.Path) -> dict[str, str]:
    # subprocess resolves argv and every PATH component from its repository cwd.
    search_path = os.pathsep.join(str(root / component) for component in os.get_exec_path(env))
    command = str(root / name) if os.path.dirname(name) else name
    target = shutil.which(command, path=search_path)
    if not target:
        raise Unavailable(f"unresolved check tool: {name}")
    path = pathlib.Path(target)
    if not path.is_absolute():
        path = root / path
    return {"invocation": name, "path": str(path.resolve()), "sha256": file_digest(path)}


def tree_digest(root: pathlib.Path) -> str:
    """Every entry under `root` by relative path: a file by mode and bytes, a link by target, a folder by mode.

    A link's text does not change when the file it names does, so a link must resolve inside `root`, whose
    entries are all hashed here; one that leaves the tree, dangles or loops refuses the binding.
    """
    entries = {}
    for entry in sorted(root.rglob("*")):
        key = str(entry.relative_to(root))
        if entry.is_symlink():
            try:
                target = entry.resolve(strict=True)
            except (OSError, RuntimeError):
                raise Unavailable(f"toolchain link {entry} dangles or loops") from None
            if not target.is_relative_to(root):
                raise Unavailable(f"toolchain link {entry} resolves outside its toolchain: {target}")
            entries[key] = "link:" + os.readlink(entry)
        elif entry.is_file():
            entries[key] = file_digest(entry)
        else:
            entries[key] = f"directory:{entry.stat().st_mode}"
    return receipt_digest(entries)


def toolchain_selections(tools: list[str], commands: list[list[str]]) -> list[tuple[str, str | None]]:
    """Each (tool, explicit toolchain or None) the binding can see: `cargo +nightly`, `rustup run nightly`, a declared `+nightly`.

    A Makefile's own `+toolchain` is invisible here, so the declaration names it as a `+<toolchain>` tool.
    """
    selections: list[tuple[str, str | None]] = [(name, None) for name in tools if not name.startswith("+")]
    selections += [("cargo", name[1:]) for name in tools if name.startswith("+")]
    for argv in commands:
        if len(argv) > 1 and argv[1].startswith("+"):
            selections.append((argv[0], argv[1][1:]))
        elif len(argv) > 2 and os.path.basename(argv[0]) == "rustup" and argv[1] == "run":
            selections.append(("cargo", argv[2]))
    return selections


def toolchain_identities(selections: list[tuple[str, str | None]], env: Mapping[str, str],
                         root: pathlib.Path) -> list[dict[str, str]]:
    """Each rustup toolchain a tool runs from, by contents: a proxy's bytes and a toolchain's name bind nothing (sd:2328).

    `rustup which` runs in the check's cwd and environment, so it honours `rust-toolchain.toml` and
    `RUSTUP_TOOLCHAIN` as the check will; it never installs. An explicit selection it cannot answer refuses.
    """
    search_path = os.pathsep.join(str(root / component) for component in os.get_exec_path(env))
    rustup = shutil.which("rustup", path=search_path)
    found = {}
    for name, chosen in selections:
        if not rustup:
            if chosen is not None:
                raise Unavailable(f"cannot bind toolchain +{chosen} for {name}: no rustup")
            continue
        selector = ["--toolchain", chosen] if chosen is not None else []
        answer = subprocess.run([rustup, "which", *selector, os.path.basename(name)], cwd=root,
                                env={**env, "RUSTUP_AUTO_INSTALL": "0"}, capture_output=True, text=True, timeout=30, check=False)
        if answer.returncode != 0 and chosen is not None:
            raise Unavailable(f"cannot bind toolchain +{chosen} for {name}: {answer.stderr.strip()[:200]}")
        if answer.returncode != 0:
            continue  # not a toolchain binary; its own bytes are already bound
        binary = pathlib.Path(answer.stdout.strip())
        if not binary.is_absolute() or binary.parent.name != "bin" or not binary.parent.parent.is_dir():
            raise Unavailable(f"rustup named no toolchain for {name}: {answer.stdout.strip()!r}")
        toolchain = binary.parent.parent.resolve()
        if str(toolchain) not in found:
            found[str(toolchain)] = {"path": str(toolchain), "sha256": tree_digest(toolchain)}
    return [found[key] for key in sorted(found)]


def check_binding(root: pathlib.Path, env: Mapping[str, str]) -> dict[str, Any]:
    root = root.resolve()
    if sd_lib.git_output(["status", "--porcelain", "--untracked-files=all"], root) != "":
        raise Unavailable("reuse requires a clean committed checkout")
    if sd_lib.git_output(["ls-files", "--error-unmatch", "--", CONTRACT], root) != CONTRACT:
        raise declaration_needed("reuse requires a tracked dependency declaration")
    value = reuse_contract(root)
    controlled = receipt_environment(value, env)
    detection = sd_lib.detect_entrypoints(root)
    if not detection.commands:
        raise Unavailable("there is no full check to record")
    tools = sorted(set(value["tools"]) | {argv[0] for argv in detection.commands.values()})
    build_outputs(root, value)
    files = dependency_files(root, value["dependencies"], secret_name_exceptions(root, value))
    files.update({"pack:" + name: file_digest(BIN / name) for name in ("sd-check", "sd_check_receipts.py", "sd_lib.py")})
    for name in ("CLAUDE.local.md", CONTRACT):
        path = sd_lib.local_block_path(root) if name == "CLAUDE.local.md" else root / name
        files["policy:" + name] = file_digest(path) if path.exists() else "absent"
    # The row's review declaration (sd:5109) and its policy's test recipe (sd:6882); an unread one refuses the binding.
    try:
        declared, policy = (sd_lib.repo_declaration(root, kind) for kind in ("review", "policy"))
    except sd_lib.DatabaseUnreadable as error:
        raise Unavailable(f"the review declaration or test recipe cannot be read: {error}") from None
    controlled = receipt_environment(value, {**env, **recipe_values(root, (policy or {}).get("test") or {}, env)})
    files["policy:review_declaration"] = hashlib.sha256(json.dumps(declared, sort_keys=True).encode()).hexdigest()
    files["policy:test_recipe"] = sd_lib.sibling("sd_repo_policy", "sd_repo_policy.py").recipe_digest(policy, controlled)
    return {"schema_version": 1, "checkout": str(root), "head": sd_lib.git_output(["rev-parse", "HEAD"], root),
            "tree": sd_lib.git_output(["rev-parse", "HEAD^{tree}"], root),
            "argv": [sys.executable, str(BIN / "sd-check"), "--json"],
            "detection": {"source": detection.source, "commands": detection.commands, "origin": str(detection.origin)},
            "files": files, "tools": [tool_identity(name, controlled, root) for name in tools if not name.startswith("+")],
            "toolchains": toolchain_identities(toolchain_selections(tools, list(detection.commands.values())), controlled, root),
            "python": {"executable": str(pathlib.Path(sys.executable).resolve()), "sha256": file_digest(pathlib.Path(sys.executable)),
                       "version": sys.version, "prefix": sys.prefix},
            "locale": {key: controlled.get(key) for key in ("LANG", "LC_ALL")},
            "environment_sha256": environment_digest(value, controlled)}


def full_success(result: Any, expected: Mapping[str, Any]) -> bool:
    if not isinstance(result, dict):
        return False
    if (result.get("status"), result.get("dry_run") is False, result.get("tool"), result.get("schema")) != ("pass", True, "sd-check", 1):
        return False
    checks = result.get("checks")
    if not isinstance(checks, list) or len(checks) != len(sd_lib.CHECK_NAMES):
        return False
    commands = expected["detection"]["commands"]
    for name, row in zip(sd_lib.CHECK_NAMES, checks, strict=True):
        if not isinstance(row, dict) or row.get("name") != name or row.get("command") != commands.get(name):
            return False
        wanted = "absent" if name not in commands else "skipped" if "check" in commands and name != "check" else "pass"
        if row.get("status") != wanted:
            return False
        if wanted == "pass" and (type(row.get("exit_code")) is not int or row["exit_code"] != 0):
            return False
        if wanted == "skipped" and row.get("reason") != "covered by the check entrypoint":
            return False
    return result.get("repo") == expected["checkout"]


def storage(env: Mapping[str, str], database: pathlib.Path | None, *, write: bool) -> Any:
    imported = sd_lib.import_sd_db()
    if imported.module is None:
        raise Unavailable("receipt storage requires the shared database library")
    return imported.module.connect(database or imported.module.default_path(env.get("HOME")), write=write)


def check_receipt_key(root: pathlib.Path) -> str:
    return "sd-check-receipt:v1:" + receipt_digest(str(root.resolve()))


def prepare_check_receipt(root: pathlib.Path, env: Mapping[str, str], database: pathlib.Path | None) -> tuple[dict[str, Any], int]:
    identity = check_binding(root, env)
    with closing(storage(env, database, write=True)) as connection:
        from sd_db import ship
        revision, _ = ship.read(connection, check_receipt_key(root))
        revision = ship.save(connection, check_receipt_key(root), revision, {"writer": "sd-check", "binding": identity, "state": "running"})
    return identity, revision


def store_check_receipt(root: pathlib.Path, env: Mapping[str, str], database: pathlib.Path | None,
         before: tuple[dict[str, Any], int], result: dict[str, Any]) -> int:
    identity, revision = before
    if not full_success(result, identity) or check_binding(root, env) != identity:
        raise Unavailable("check failed, was partial, or its inputs changed; no reusable receipt stored")
    with closing(storage(env, database, write=True)) as connection:
        from sd_db import ship
        return int(ship.save(connection, check_receipt_key(root), revision, {"writer": "sd-check", "binding": identity, "result": result}))


def reuse_checked_result(root: pathlib.Path, env: Mapping[str, str], database: pathlib.Path | None) -> dict[str, Any] | None:
    try:
        identity = check_binding(root, env)
        with closing(storage(env, database, write=False)) as connection:
            from sd_db import ship
            revision, row = ship.read(connection, check_receipt_key(root))
        if (set(row) != {"protocol", "writer", "binding", "result"} or row.get("writer") != "sd-check" or row.get("binding") != identity
                or not full_success(row.get("result"), identity) or check_binding(root, env) != identity):
            return None
        return {"status": "pass", "exit_code": 0, "detail": "", "checks": row["result"]["checks"],
                "source": "receipt", "receipt_revision": revision, "binding_sha256": receipt_digest(identity)}
    except Exception:
        return None  # Unverifiable evidence runs the check; it never grants a pass.
