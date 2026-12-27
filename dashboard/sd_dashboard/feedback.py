"""Feedback about the page shown, filed as a private item with a snapshot of that page (sd:15969).

The shell's Feedback button posts the text, where the page stood and a copy of its markup. In order:

1. One transaction files the item, in the repository the page's code comes from, with a first note that holds the page's
   label, address, window, scroll position and browser.
2. The snapshot is checked and written to `state_dir()`, never to a checkout: it shows private rows.
3. A second note names that file and this host. The note is what ties the file to the item, so a file with no note is no
   item's, and one the note cannot be written for is removed.

A refusal or failure in step 2 or 3 leaves the item and its text; the answer and a note say why.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import sqlite3
import tempfile
import textwrap
from pathlib import Path

from sd_db import workflow
from sd_db.errors import SdDbError
from sd_db.ship import this_host

SNAPSHOT_BYTES = 2 * 1024 * 1024
TEXT_CHARS = 20000
#: The largest request the page sends: it cuts a larger copy to one character over the cap, so `checked` refuses it and the
#: text still arrives. JSON writes a character as at most six bytes; the rest is the text and the page's facts.
BODY_BYTES = 6 * (SNAPSHOT_BYTES + 1 + TEXT_CHARS) + 65536
#: The snapshot is a page's own markup, so it runs nothing and reaches nothing. The sandbox gives it an origin of its own,
#: which `'self'` never matches, so only what the copy holds as `data:` can load.
POLICY = "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:"
#: The first note's facts: each label and the key the page sends it under.
FACTS = (("Page", "page"), ("Address", "address"), ("Window", "window"), ("Scroll", "scroll"), ("Browser", "agent"))
#: The window's size, in the first note: the preview draws the page at it.
SIZE = re.compile(r"^Window: ([1-9]\d{1,4}) × ([1-9]\d{1,4})$", re.M)
KEPT = re.compile(r"Snapshot of the page: (([1-9]\d*)-[0-9a-f]{12}\.html) on host (\S+), .*")


def state_dir() -> Path:
    # shortcut: no retention, one file per feedback item; add a sweep of done items' files when the folder passes 200 MB.
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "system" / "feedback"


def checked(snapshot) -> bytes:
    """The snapshot's bytes, or a `ValueError` that says why it is not kept."""
    if not isinstance(snapshot, str) or not snapshot:
        raise ValueError("the page sent an empty one")
    try:
        # A character is a byte or more, so the cut never lets a larger text through and bounds the work on a huge one.
        data = snapshot[:SNAPSHOT_BYTES + 1].encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("it is not UTF-8 text") from None
    if len(data) > SNAPSHOT_BYTES:
        raise ValueError(f"it is over the {SNAPSHOT_BYTES // (1024 * 1024)} MB limit")
    return data


def _line(value) -> str:
    """A fact the page sent, as one bounded line."""
    return re.sub(r"\s+", " ", value).strip()[:2000] if isinstance(value, str) else ""


def request(values: dict):
    """`POST /api/feedback`. Any other key is ignored: the server names the repository, from the page's label."""
    text = values.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Write what happened first.")
    if len(text) > TEXT_CHARS:
        raise ValueError(f"Feedback is at most {TEXT_CHARS} characters.")
    return lambda connection: file(connection, text.strip(), {key: _line(values.get(key)) for _, key in FACTS}, values)


def _repository(connection, page: str) -> str | None:
    """The registered repository the page's code comes from: its checkout, else the one its origin names, as for a
    worktree. None when no row holds either."""
    from sd_db import repos

    from . import v2

    root = v2.page_root(page)
    if not root:
        return None
    row = repos.row_for(connection, root) or repos.row_for(connection, repos.registered_for(connection, root, repos.detect(root)[0]))
    return row["path"] if row else None


def file(connection, text: str, facts: dict, values: dict) -> tuple[int, dict]:
    title = textwrap.shorten(f"Feedback on {facts['page'] or 'a page'}: {text.splitlines()[0]}", 120, placeholder="…")
    repo = _repository(connection, facts["page"])  # it may run git, so before the write lock
    with workflow.transaction(connection):
        state = workflow.capture_task(connection, title=title, body=text, repo=repo, who="dashboard")
        item = state["item"]["id"]
        said = [f"{label}: {facts[key] or 'not given'}" for label, key in FACTS]
        if repo is None:
            said.append("This item has no repository, because the one that holds the page's code is not registered.")
        workflow.add_item_note(connection, item, body="\n".join(said), who="dashboard")
    message = f"Filed sd:{item}"
    if "snapshot" in values:
        try:
            _keep(connection, item, checked(values["snapshot"]))
            message += " with a snapshot of the page"
        except (OSError, ValueError, SdDbError, sqlite3.Error) as problem:
            message += f"; the snapshot was not saved: {problem}"
            with contextlib.suppress(SdDbError, sqlite3.Error):  # the answer says it too
                workflow.add_item_note(connection, item, body=f"Snapshot not saved: {problem}", who="dashboard")
    return 201, {"item": {"id": item}, "message": message}


def _keep(connection, item: int, data: bytes) -> None:
    folder = state_dir()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    kept = folder / f"{item}-{hashlib.sha256(data).hexdigest()[:12]}.html"
    with tempfile.NamedTemporaryFile(dir=folder, prefix=".part-", delete=False) as sink:
        part = Path(sink.name)
        try:
            sink.write(data)
            sink.flush()
            os.replace(part, kept)
        except OSError:
            part.unlink(missing_ok=True)
            raise
    try:
        workflow.add_item_note(connection, item, who="dashboard",
                               body=f"Snapshot of the page: {kept.name} on host {this_host()}, {len(data) / 1024:.0f} KB")
    except (SdDbError, sqlite3.Error):
        kept.unlink(missing_ok=True)
        raise


def held(item: int, notes) -> dict | None:
    """The snapshot an item's notes name, for its Details: `{href, host, here, size}`, `href` None when this host has no
    file and `size` the window's `[width, height]`, None when no note says it. None for an item with no snapshot."""
    found = _named(item, notes)
    if found is None:
        return None
    path, host = found
    here = host == this_host()
    size = next((said for note in notes if note["kind"] == "comment" and (said := SIZE.search(note["body"] or ""))), None)
    return {"href": f"/api/feedback/{item}" if here and path.is_file() else None, "host": host, "here": here,
            "size": [int(size[1]), int(size[2])] if size else None}


def _named(item: int, notes) -> tuple[Path, str] | None:
    """The file and host the item's own snapshot note names; the pattern lets no path through."""
    for note in notes:
        found = KEPT.fullmatch(note["body"] or "") if note["kind"] == "comment" else None
        if found and int(found[2]) == item:
            return state_dir() / found[1], found[3]
    return None


def read(connection, item: int) -> bytes | None:
    """The bytes of the item's snapshot, or None when this host holds none."""
    found = _named(item, workflow.item_state(connection, item)["notes"])
    if found is None or found[1] != this_host():
        return None
    try:
        return found[0].read_bytes()
    except FileNotFoundError:
        return None
