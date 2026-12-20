"""The changed docs of a watched repository (sd:13964): which paths are docs, their bounded text for the
weekly review, and the prompt blocks that carry it.

Out of `sd_skill_intake`, which is at its line ceiling. The git call, its error and the escaping stay
there and are read when called (`_intake`), so a test that patches `sd_skill_intake._git` reaches these
reads too.
"""

from __future__ import annotations

import pathlib
import resource
from typing import Any

#: What a watch digest calls a document: prose a reader can adopt ideas from.
DOC_SUFFIXES = (".md", ".mdx", ".rst", ".txt", ".adoc")
#: The review reads the text of at most this many changed docs, each cut at DOC_TEXT_CHARS characters; a blob
#: over DOC_BLOB_BYTES is not read.
DOC_TEXT_FILES = 8
DOC_TEXT_CHARS = 1500
DOC_BLOB_BYTES = 512 * 1024
#: What a one-blob fetch writes beside the blob: the pack's header and trailer, its index, the promisor mark.
PACK_SLACK = 4096


def _intake() -> Any:
    """`sd_skill_intake`, which imports this module at its top: read when called, so neither import waits."""
    import sd_skill_intake  # noqa: PLC0415

    return sd_skill_intake


def is_doc(path: str) -> bool:
    lowered = path.lower()
    return lowered.endswith(DOC_SUFFIXES) or lowered.startswith("docs/") or "/docs/" in lowered


def file_limit(size: int | None) -> Any:
    """A child's start hook that lets it, and the children it starts, write no file past `size` bytes; None
    for no `size`, which limits nothing."""

    if size is None:
        return None
    cap: int = size

    def limit() -> None:
        _soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
        resource.setrlimit(resource.RLIMIT_FSIZE, (cap if hard == resource.RLIM_INFINITY else min(cap, hard), hard))
    return limit


def doc_texts(work: pathlib.Path, remote: str, head: str, paths: list[str]) -> list[dict[str, str]]:
    """The first DOC_TEXT_FILES of `paths` still at `head`, each `{"path", "text"}` cut at DOC_TEXT_CHARS.

    The digest's fetch took no blobs, and no local read may fetch one lazily behind the caps: each runs
    with `--no-lazy-fetch` (review of build/sd-3818). A failure costs one doc its text, or every doc's
    when the listing fails; the review runs on the digest either way, each doc saying why.
    """

    intake, shown = _intake(), paths[:DOC_TEXT_FILES]
    try:
        listed = intake._git(work, "--no-lazy-fetch", "--literal-pathspecs", "ls-tree", "-z", head, "--",
                             *shown).split("\0")
    except intake.IntakeError as error:
        return [{"path": path, "text": f"(text not read: {error})"} for path in shown]
    blobs = {}
    for line in listed:
        meta, _tab, path = line.partition("\t")
        fields = meta.split()
        if len(fields) == 3 and fields[1] == "blob" and intake.SHA_RE.fullmatch(fields[2]):
            blobs[path] = fields[2]
    out = []
    for path in shown:
        try:
            text = _doc_text(work, remote, blobs[path]) if path in blobs else "(deleted at the new head)"
        except (intake.IntakeError, ValueError) as error:
            text = f"(text not read: {error})"
        out.append({"path": path, "text": text})
    return out


def _doc_text(work: pathlib.Path, remote: str, oid: str) -> str:
    """One blob's text, cut at DOC_TEXT_CHARS, or a line saying it is over DOC_BLOB_BYTES.

    No server says a blob's size before it sends it, so the blob is fetched alone under a file-size
    limit of DOC_BLOB_BYTES: git cannot write a larger pack, and the fetch fails while it downloads
    (second review of build/sd-3818). A blob that packs under the limit and unpacks over it is
    measured, then not read.
    """

    git = _intake()._git
    git(work, "fetch", "-q", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules", remote, oid,
        fsize=DOC_BLOB_BYTES + PACK_SLACK)
    size = int(git(work, "--no-lazy-fetch", "cat-file", "-s", oid).strip())
    if size > DOC_BLOB_BYTES:
        return f"({size} bytes, not read)"
    text = git(work, "--no-lazy-fetch", "cat-file", "blob", oid, text=False).decode("utf-8", "replace")
    return text[:DOC_TEXT_CHARS] + (" …(cut)" if len(text) > DOC_TEXT_CHARS else "")


def doc_quoted(text: str) -> str:
    """Upstream text made inert inside the prompt's tags: escaped as `_printable` does, and no `<` to open or
    close one."""

    return _intake()._printable(text).replace("&", "&amp;").replace("<", "&lt;").replace('"', "&quot;")


def doc_blocks(report: dict[str, Any]) -> str:
    """The review prompt's `<doc>` blocks, one per entry of the report's `doc_texts`; "" with none."""

    return "".join(f'\n<doc path="{doc_quoted(each["path"][:200])}">\n{doc_quoted(each["text"])}\n</doc>'
                   for each in report.get("doc_texts", []))
