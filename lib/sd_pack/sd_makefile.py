"""What a repository's Makefile defines, as `sd-check`'s detection reads it (`sd_lib.detect_entrypoints`)."""

from __future__ import annotations

import pathlib
import re

TARGET_RE = re.compile(r"^(?P<names>[^\t#=:]+):(?!=)")
#: A recipe line that hands its target to the Makefile a downloaded ci-buildtools ships (sd:15245).
CI_BUILDTOOLS_RE = re.compile(r"(?:^|\s)-f\s*ci-buildtools/Makefile(?:\s|$)")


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
    """Whether every recipe line of target `name` runs `make -f ci-buildtools/Makefile`: that Makefile needs a
    download and a token, so on a laptop it fails where the package.json script passes (sd:15245)."""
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
    return bool(recipe) and all(CI_BUILDTOOLS_RE.search(line) for line in recipe)
