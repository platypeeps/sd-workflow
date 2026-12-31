"""Studio's files (sd:6920): the path rules of `/studio/files/`, which `server._studio_file` answers.

The screen is the Studio plugin's since sd:16367. This route stayed: a plugin's raw route answers whole bytes and gets no
`Range`, and a film reaches hundreds of megabytes.

**The address.** `/studio/files/<repo key>/<path in the repository>`, each segment percent-encoded. A repository's key is
its folder name; two registered repositories with one name each take their path under `REPO_ROOT` with `-` for `/`
(`alpha-tools`, `beta-tools`), so both are served (sd:7392). A key that two still share is neither's.

**What is served.** A file passes `designs.resolve`'s rules with `TYPES` here: every folder a name, the file's own name a
`file_name` (a title with spaces and `!` is one, sd:7395), the resolved file inside the repository. It also sits inside a
root that a project names now: a project is a folder whose `project.json` has a `kind`, found by a walk a few folders deep
that skips dot folders and build output, and `roots` there maps a role to a folder inside the project's. A kind's `OUTPUTS`,
the files its tool renders outside any root (sd:7514), are each served by name, resolving to itself. The rest is a 404.

**The policy.** An image answers under `POLICY`, a sandbox, so an opened SVG runs nothing; audio and video under
`MEDIA_POLICY`, the same without the sandbox, whose null origin Chrome refuses to play (sd:7513).

**Seeking.** `.mp4`, `.mp3` and `.wav` answer `Range: bytes=` with 206 and `Content-Range` (`byte_range`): past the end
is 416, and a header that does not parse, or asks for several ranges, gets the whole file (200).
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from pathlib import Path
from urllib.parse import unquote

from . import designs

#: The tree the projects sit under; the collectors and the Documents scan read the same variable.
REPO_ROOT_DEFAULT = "~/repos"

#: The file that makes a folder a project.
PROJECT = "project.json"

ROLES = ("reference", "candidates", "selected", "print", "stickers", "previews", "media")
#: The files a kind's tool renders outside any root (decision #43036, sd:7514), relative to the project's folder. An entry
#: ending in `/` is a folder: its own files are served, no deeper one.
OUTPUTS = {"song": ("final-video.mp4", "illustrated-film/renders/")}

#: The media the gallery serves, each with its type. Anything else is a 404: no page, script or Markdown.
TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".mp4": "video/mp4",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
}

#: The types a player seeks in, so they answer a Range.
RANGED = (".mp4", ".mp3", ".wav")

#: The most one 206 carries; an open range (`bytes=0-`) gets this much and its Content-Range says so.
CHUNK = 8 * 1024 * 1024

#: How deep below a repository the walk looks for `project.json`, and the folders it never enters.
DEPTH = 4
SKIP = frozenset({"node_modules", "target", "venv", "dist", "build", "__pycache__"})

#: A served file's policy, replacing the dashboard's for that response: nothing runs, nothing loads but itself.
POLICY = "sandbox; default-src 'none'; img-src 'self'; media-src 'self'; style-src 'unsafe-inline'"
#: The `RANGED` types' policy (sd:7513): under `sandbox` a media document has origin null, and Chrome blocks its own
#: load (CORS, ERR_FAILED), so nothing plays. Audio and video run no script; `default-src 'none'` and nosniff stay.
MEDIA_POLICY = POLICY.removeprefix("sandbox; ")


def file_name(name: str) -> bool:
    """Whether a gallery file may carry `name` (sd:7395): a render is named like its title (`Song Title!.mp4`), so any
    name but one that starts with a dot (`.`, `..`, a hidden file), holds a `/`, or holds a control or format character
    (NUL, a tab, a right-to-left override). Its folders stay `designs.SEGMENT`s."""
    return (bool(name) and not name.startswith(".") and "/" not in name
            and not any(unicodedata.category(c) in ("Cc", "Cf") for c in name))


def repositories(connection, repo_root: Path | None = None) -> dict[str, Path]:
    """key -> checkout for each registered repository under `REPO_ROOT`; none for a `REPO_ROOT` that does not resolve.

    A key is the checkout's folder name; two checkouts of one name each take their path under `REPO_ROOT`, its folders
    joined by `-` (`alpha/tools` is `alpha-tools`), so both are served (sd:7392). A key that is still not one checkout's
    is neither's."""
    from sd_db import repos

    try:
        base = Path(repo_root or os.environ.get("REPO_ROOT", REPO_ROOT_DEFAULT)).expanduser().resolve(strict=True)
    except (OSError, RuntimeError):
        return {}
    named: dict[str, set[Path]] = {}
    for row in repos.registered(connection):
        path = Path(str(row["path"])).expanduser()
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if resolved == base or not resolved.is_relative_to(base) or not resolved.is_dir():
            continue
        if designs.SEGMENT.fullmatch(resolved.name):
            named.setdefault(resolved.name, set()).add(resolved)
    claims: dict[str, set[Path]] = {}
    for name, paths in named.items():
        for path in paths:
            claims.setdefault(name if len(paths) == 1 else "-".join(path.relative_to(base).parts), set()).add(path)
    return {key: next(iter(paths)) for key, paths in claims.items() if len(paths) == 1 and designs.SEGMENT.fullmatch(key)}


def _project_files(checkout: Path) -> list[Path]:
    """Every `project.json` within `DEPTH` folders of the checkout; dot folders and build output skipped."""
    out = []
    for current, folders, files in os.walk(checkout):
        depth = len(Path(current).relative_to(checkout).parts)
        folders[:] = [f for f in folders if designs.SEGMENT.fullmatch(f) and f not in SKIP] if depth < DEPTH else []
        if PROJECT in files:
            out.append(Path(current) / PROJECT)
    return out


def _names(manifest: Path, asked: Path, target: Path) -> bool:
    """Whether the project of `manifest` serves `target`, the file `asked` resolves to: inside one of its roots, or one of
    its kind's `OUTPUTS`. A `project.json` that does not parse, or has no `kind` (another tool's), serves nothing."""
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        base = manifest.parent.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return False
    if not isinstance(data, dict) or "kind" not in data:
        return False
    roots = data.get("roots")
    for role, value in roots.items() if isinstance(roots, dict) else ():
        segments = value.split("/") if isinstance(value, str) else []
        if role not in ROLES or not segments or not all(designs.SEGMENT.fullmatch(s) for s in segments):
            continue
        try:
            root = base.joinpath(*segments).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if root.is_relative_to(base) and root.is_dir() and target.is_relative_to(root):
            return True
    outputs = OUTPUTS.get(data["kind"], ()) if isinstance(data["kind"], str) else ()
    # An output resolves to itself: one that links elsewhere, even to a sibling, is not served.
    return target == asked and any(target.parent == base / name if name.endswith("/") else target == base / name for name in outputs)


def located(connection, tail: str, repo_root: Path | None = None) -> tuple[Path, str] | None:
    """The file `/studio/files/<tail>` names and its type, or None: in a registered repository, passing `designs.resolve`
    with `TYPES` and `file_name`, and named by a project of that repository now. `tail` is percent-encoded, as the URL
    carries it."""
    key, _, rest = tail.partition("/")
    checkout = repositories(connection, repo_root).get(key)
    if checkout is None or not rest:
        return None
    found = designs.resolve(rest, checkout, TYPES, file_name)
    if found is None:
        return None
    asked = checkout.joinpath(*unquote(rest).split("/"))
    return found if any(_names(manifest, asked, found[0]) for manifest in _project_files(checkout)) else None


def policy(target: Path) -> str:
    """The Content-Security-Policy a served file answers under: `MEDIA_POLICY` for a `RANGED` type, else `POLICY`."""
    return MEDIA_POLICY if target.suffix.lower() in RANGED else POLICY


def byte_range(header: str | None, size: int) -> tuple[int, int, int]:
    """(status, start, length) for a `Range` header on a file of `size` bytes.

    200 and the whole file for no header, a malformed one or several ranges; 416 (start and length 0) for a range
    that starts past the end; 206 otherwise, at most `CHUNK` bytes.
    """
    whole = (200, 0, size)
    if not header:
        return whole
    match = re.fullmatch(r"\s*bytes=(\d*)-(\d*)\s*", header)
    if match is None or match[1] == match[2] == "":
        return whole
    if match[1] == "":
        suffix = int(match[2])
        if suffix == 0 or size == 0:
            return 416, 0, 0
        start, end = max(size - suffix, 0), size - 1
    else:
        start = int(match[1])
        end = int(match[2]) if match[2] else size - 1
        if match[2] and end < start:
            return whole
        if start >= size:
            return 416, 0, 0
        end = min(end, size - 1)
    return 206, start, min(end - start + 1, CHUNK)
