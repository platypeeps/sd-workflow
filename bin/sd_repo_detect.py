"""`sd repo detect` (sd:12017): a policy proposed from a repository's own files, beside the effective one.

Design: docs/work/2026-11-30-org-contribution-profiles/design.md, Approach 3. It reads the commitlint config,
`Jenkinsfile`, the DCO config, the PR template, `CODEOWNERS` and `CONTRIBUTING.md`, and writes nothing: the
operator applies a proposal with `sd-db repo declare PATH policy JSON`. A file it cannot read, or one it reads
but cannot place, is named in a note and proposes nothing (design § Failure table, row Detect).
"""

from __future__ import annotations

import json
import pathlib
import re
from typing import Any

#: The types `@commitlint/config-conventional` allows, for a config that extends it and lists none.
CONVENTIONAL = ("build", "chore", "ci", "docs", "feat", "fix", "perf", "refactor", "revert", "style", "test")
#: Where commitlint looks, in its own order (cosmiconfig's): `package.json` first, under its `commitlint` key.
#: The first that exists is the config; the reader never answers from a lower one (review of sd:12017).
COMMITLINT = ("package.json", ".commitlintrc", ".commitlintrc.json", ".commitlintrc.yaml", ".commitlintrc.yml",
              ".commitlintrc.js", ".commitlintrc.cjs", ".commitlintrc.mjs", ".commitlintrc.ts", ".commitlintrc.cts",
              "commitlint.config.js", "commitlint.config.cjs", "commitlint.config.mjs", "commitlint.config.ts",
              "commitlint.config.cts")
TEMPLATES = (".github/pull_request_template.md", ".github/PULL_REQUEST_TEMPLATE.md", "pull_request_template.md",
             "PULL_REQUEST_TEMPLATE.md", "docs/pull_request_template.md")
CODEOWNERS = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")
DCO = (".github/dco.yml",)
CLA = (".clabot", ".github/cla.yml", ".github/workflows/cla.yml")
#: A config file larger than this is not one; it is named and not read.
MAX_BYTES = 256 * 1024
TYPE = re.compile(r"^[a-z][a-z0-9-]*\Z")


class Unread(Exception):
    """A file that exists and was not read; its message is the note."""


def repo_text(root: pathlib.Path, name: str) -> str | None:
    """`name`'s text under `root`; None when absent; raises `Unread` for one outside the tree, too big or not text."""
    path = root / name
    if not path.exists() and not path.is_symlink():
        return None
    try:
        real = path.resolve(strict=True)
    except OSError:
        raise Unread("it is a link that leads nowhere") from None
    if not real.is_relative_to(root.resolve()):
        raise Unread("it leads outside the repository")
    if not real.is_file():
        raise Unread("it is not a file")
    if real.stat().st_size > MAX_BYTES:
        raise Unread(f"it is over {MAX_BYTES} bytes")
    try:
        return real.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise Unread(f"{type(error).__name__}") from None


def _rule(rules: dict, name: str) -> Any:
    """`(when, value)` of an enabled rule, None for an absent or disabled one (level 0); `Unread` for an odd shape."""
    if name not in rules:
        return None
    rule = rules[name]
    if not (isinstance(rule, list) and 2 <= len(rule) <= 3 and type(rule[0]) is int and rule[0] in (0, 1, 2)
            and rule[1] in ("always", "never")):
        raise Unread(f"its rule {name} is not [level, always|never, value]")
    return None if rule[0] == 0 else (rule[1], rule[2] if len(rule) > 2 else None)


def _extends(config: dict) -> list[str]:
    """The config's `extends`, one name or a list of names; `Unread` for any other shape."""
    held = config.get("extends")
    if held is None:
        return []
    if isinstance(held, str):
        return [held]
    if isinstance(held, list) and all(isinstance(name, str) for name in held):
        return held
    raise Unread("its extends is not a name or a list of names")


def from_object(config: Any) -> dict[str, Any]:
    """`commit_convention` keys from a parsed commitlint config; each field's shape is checked before use."""
    if not isinstance(config, dict):
        raise Unread("it holds no commitlint object")
    rules = config.get("rules") or {}
    if not isinstance(rules, dict):
        raise Unread("its rules are not an object")
    found: dict[str, Any] = {}
    extends = _extends(config)
    types = _rule(rules, "type-enum")
    if types is not None:
        if not (types[0] == "always" and isinstance(types[1], list) and types[1]
                and all(isinstance(word, str) and TYPE.match(word) for word in types[1])):
            raise Unread("its type-enum is not always with a list of commit types")
        found["types"] = list(types[1])
    elif "type-enum" not in rules and "@commitlint/config-conventional" in extends:
        found["types"] = list(CONVENTIONAL)
    for rule, key in (("header-max-length", "title_max"), ("body-max-line-length", "line_max")):
        held = _rule(rules, rule)
        if held and held[0] == "always" and type(held[1]) is int and 20 <= held[1] <= 1000:
            found[key] = held[1]
    if _rule(rules, "body-empty") == ("never", None):
        found["body"] = "required"
    return found


#: A quoted JavaScript string with no escape or newline, and a literal list of them.
STRING = r"""(?:'[^'\\\n]*'|"[^"\\\n]*")"""
STRINGS = rf"\[\s*(?:{STRING}\s*(?:,\s*{STRING}\s*)*,?\s*)?\]"


def _strings(text: str) -> list[str]:
    return [word[1:-1] for word in re.findall(STRING, text)]


def _code(text: str) -> str:
    """`text` with its `//` and `/* */` comments blanked; a quote opens a string a comment marker inside keeps."""
    out, index, quote = [], 0, None
    while index < len(text):
        char = text[index]
        if quote:
            out.append(char)
            if char == "\\" and index + 1 < len(text):
                out.append(text[index + 1])
                index += 1
            elif char == quote or char == "\n":
                quote = None
        elif char in "'\"`":
            quote = char
            out.append(char)
        elif text.startswith("//", index):
            index = text.find("\n", index)
            index = len(text) if index < 0 else index
            continue
        elif text.startswith("/*", index):
            close = text.find("*/", index + 2)
            index = len(text) if close < 0 else close + 2
            out.append(" ")
            continue
        else:
            out.append(char)
        index += 1
    return "".join(out)


def _once(code: str, key: str, value: str) -> re.Match | None:
    """The one `key: value` in `code`; None when `key` is absent; `Unread` when it is there twice or not literal."""
    hits = list(re.finditer(key, code))
    if not hits:
        return None
    if len(hits) > 1:
        raise Unread(f"it sets {hits[0][0].strip()} {len(hits)} times")
    literal = re.compile(rf"\s*:\s*{value}").match(code, hits[0].end())
    if literal is None:
        raise Unread(f"its {hits[0][0].strip()} is not a literal")
    return literal


def from_script(text: str) -> dict[str, Any]:
    """The same keys from a JavaScript or TypeScript config, read by pattern, never run (review of sd:12017).

    Comments are blanked first. Each key read must appear once, its value a literal: a computed list (a spread,
    a variable) or a rule set twice is a note, never half a list or the first of two.
    """
    code = _code(text)
    config: dict[str, Any] = {"rules": {}}
    # A key, bare or quoted, before its colon: TypeScript's `extends` keyword is none.
    extends = _once(code, r"""(?<![\w$.'"])(?:extends|'extends'|"extends")(?=\s*:)""", rf"({STRINGS}|{STRING})")
    if extends is not None:
        config["extends"] = _strings(extends[1])
    rule = rf"\[\s*([012])\s*,\s*['\"](always|never)['\"]\s*(?:,\s*({STRINGS}|\d+))?\s*,?\s*\]"
    for name in ("type-enum", "header-max-length", "body-max-line-length", "body-empty"):
        hit = _once(code, rf"""['"]{re.escape(name)}['"]""", rule)
        if hit is None:
            continue
        if not re.search(r"""(?<![\w$.])(?:rules|'rules'|"rules")\s*:""", code[:hit.start()]):
            raise Unread(f"its {name} sits in no rules object")
        value: Any = None
        if hit[3] is not None:
            value = _strings(hit[3]) if hit[3].startswith("[") else int(hit[3])
        config["rules"][name] = [int(hit[1]), hit[2], *([] if value is None else [value])]
    return from_object(config)


def _config(name: str, text: str) -> dict[str, Any] | None:
    """`name`'s `commit_convention` keys; None for a `package.json` that holds no commitlint config."""
    if name == "package.json":
        held = json.loads(text)
        if not isinstance(held, dict) or "commitlint" not in held:
            return None
        return from_object(held["commitlint"])
    if name.endswith((".yaml", ".yml")):
        raise Unread("a YAML config; copy its type-enum by hand")
    if name.endswith(("rc", ".json")):
        return from_object(json.loads(text))
    return from_script(text)


def commitlint(root: pathlib.Path, notes: list[str]) -> dict[str, Any]:
    """The config commitlint picks, the first of `COMMITLINT` that exists; empty when it does not read.

    One that does not read is named and ends the search: a lower-priority file is not the config, and its
    types would be a proposal commitlint never enforces.
    """
    for name in COMMITLINT:
        try:
            text = repo_text(root, name)
            found = None if text is None else _config(name, text)
        except (Unread, ValueError, RecursionError) as error:
            notes.append(f"{name}: not read: {error}")
            return {}
        if found is not None:
            notes.append(f"{name}: read as the commitlint config")
            return found
    return {}


def detect(root: pathlib.Path) -> dict[str, Any]:
    """`{"proposed": policy, "notes": [...]}` from the files under `root`; reads only, writes nothing."""
    notes: list[str] = []
    proposed: dict[str, Any] = {}
    convention = commitlint(root, notes)

    def present(name: str) -> str | None:
        try:
            return repo_text(root, name)
        except Unread as error:
            notes.append(f"{name}: not read: {error}")
            return None

    jenkins = present("Jenkinsfile")
    if jenkins is not None:
        proposed["ci"] = {"provider": "jenkins"}
        notes.append("Jenkinsfile: ci.provider jenkins; add ci.url and ci.job by hand")
        if re.search(r"^\s*commitlint\s*\(", jenkins, re.MULTILINE):
            notes.append("Jenkinsfile: runs commitlint(), whose types its shared library holds; declare them by hand")
    contributing = present("CONTRIBUTING.md") or ""
    dco = [name for name in DCO if present(name) is not None]
    if dco or re.search(r"Developer Certificate of Origin|^Signed-off-by:", contributing, re.MULTILINE):
        convention["trailers"] = ["Signed-off-by: {author}"]
        notes.append(f"{dco[0] if dco else 'CONTRIBUTING.md'}: asks for a DCO sign-off")
    cla = [name for name in CLA if present(name) is not None]
    if cla or re.search(r"Contributor License Agreement", contributing):
        notes.append(f"{cla[0] if cla else 'CONTRIBUTING.md'}: names a CLA; no policy key holds it yet (sd:11412)")
    for kind, names in (("PR template", TEMPLATES), ("CODEOWNERS", CODEOWNERS)):
        held = next((name for name in names if present(name) is not None), None)
        if held:
            notes.append(f"{held}: a {kind}, read live; no policy key holds it")
    if convention:
        proposed["commit_convention"] = convention
    return {"proposed": proposed, "notes": notes}
