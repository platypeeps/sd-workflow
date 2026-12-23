"""What a repository's Makefile defines, as `sd-check`'s detection reads it (`sd_lib.detect_entrypoints`)."""

from __future__ import annotations

import pathlib
import re

TARGET_RE = re.compile(r"^(?P<names>[^\t#=:]+):(?!=)")
#: A recipe line that only hands its target to the Makefile a downloaded ci-buildtools ships (sd:15245): a second
#: command, a pipe or a continued line is work of its own (sd:15501).
CI_BUILDTOOLS_RE = re.compile(r"\t[@+-]*\s*(?:make|\$\(MAKE\))\s+-f\s*ci-buildtools/Makefile(?P<words>\s[^;&|<>`\\]*)")


def _only_names(words: list[str], name: str) -> bool:
    """Whether a handoff's words name target `name` and no other: a second one is work npm would skip (sd:15506)."""
    own = {name, "$@", "$(@)"}
    return bool(own.intersection(words)) and all(
        word in own or word == "$(MAKEOVERRIDES)" or word.startswith("-") or "=" in word for word in words)


def _lines(path: pathlib.Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").split("\n")
    except OSError:
        return []


def targets(path: pathlib.Path) -> set[str]:
    """The plain target names `path` defines: no special, pattern or variable target."""
    found: set[str] = set()
    for line in _lines(path):
        if not line or line[:1].isspace():
            continue
        match = TARGET_RE.match(line)
        if not match:
            continue
        for name in match.group("names").split():
            if name.startswith(".") or "%" in name or "$" in name:
                continue
            found.add(name)
    return found


def hands_off(path: pathlib.Path, name: str) -> bool:
    """Whether target `name` only runs `make -f ci-buildtools/Makefile`: that Makefile needs a download and a token,
    so on a laptop it fails where the package.json script passes (sd:15245). A prerequisite that is not order-only
    is work npm would skip (sd:15501)."""
    recipe: list[str] = []
    inside = False
    for line in _lines(path):
        if line.startswith("\t"):
            if inside and line.strip():
                recipe.append(line)
            continue
        if line.strip() and not line.lstrip().startswith("#"):
            match = TARGET_RE.match(line)
            inside = match is not None and name in match.group("names").split()
            if match and inside and re.split(r"[|#]", line[match.end():])[0].strip(": \t\r"):
                return False
    handoffs = [CI_BUILDTOOLS_RE.fullmatch(line.rstrip()) for line in recipe]
    return bool(handoffs) and all(found and _only_names(found["words"].split(), name) for found in handoffs)
