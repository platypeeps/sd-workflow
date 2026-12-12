"""Routine briefs: the Markdown briefs scheduled vault routines write, as `item` rows (sd:3459).

One brief is one row of kind `report`, `source` `brief`, `external_id` and
`title` its stem, `<YYYY-MM-DD> - <Series>`. It is filed `done` and stays
`done`: the quiet-report rule keeps it off work views, and the Reports
list and its verbs leave it alone (`reporting`). `body` is `{"text": <the
whole file>}`; `fields.brief` holds what a page shows without reading the
text: series, day, when it was first filed, words, a lead, the text's
sha256, and `signal_topics`, the frontmatter's `signal-topics` slugs
(sd:5798). A brief with no such key, or one filed before, has no
`signal_topics`: not recorded, which is no empty list. `sd_db.brief` is the session brief, a different thing.

**Read state** (sd:11229). `fields.read` is `{"at", "sha256"}`: when the
operator opened the brief, and the text's sha256 then. A brief is new while
no mark holds its current sha256, so a brief its routine extends reads new
again. `mark_read` writes the marks; no other store holds them.

**The row is the source of truth.** No file replaces a row that exists and
differs. `add` takes one only with a flag: `extend` when the row's text is a
strict prefix of the file (a routine appending its findings), `replace`
whatever the row holds (the operator's flag). `import_folder` adds missing
stems, lists every other difference as a conflict, and takes a file only for
a stem the operator names. No counter or time decides it: a restore rolls
those back with the rows.

**A stem is a file name.** macOS ignores case and Unicode form in one, so
stems, folders and `--replace` names are compared by `records._file_key`.
`add` and `import_folder` refuse a stem another row spells the same way,
naming both.

**No vault copy.** The row is the only copy this module keeps: the vault
copies and `render` were removed (sd:11255). `hashed` adds the `mirror-hash`
line an old copy carries, and `unhashed` and `hash_holds` read it, so an
import of a folder of old copies still matches its rows.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from . import repos
from .database import transaction
from .records import _file_key
from .reporting import MAX_REPORT
from .workflow import MissingItem, WorkflowError, _text, item_state
from .writes import (
    add_note,
    create_item,
    item_by_external,
    now,
    set_item_fields,
)

SOURCE = "brief"

#: `<YYYY-MM-DD> - <Series>`: the stem a wikilink names a brief by.
STEM = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2}) - (\S(?:.*\S)?)")

#: How much of the body, whitespace folded, a row keeps to show without its text.
LEAD = 200

#: What a conflict says about the vault copy, by `hash_holds`.
COPY = {True: "its mirror-hash matches: a copy the render wrote",
        False: "its mirror-hash does not match: a hand edit",
        None: "no mirror-hash: a hand edit or an unrendered note"}


class BriefRefused(WorkflowError):
    """A brief verb refused; nothing was written."""


class BriefUnusable(BriefRefused):
    """The file or stem is not a brief: refused before any write (`sd` exits 2)."""


class BriefConflict(BriefRefused):
    """The stem's row holds other text, and nothing allowed the file to replace it."""


class BriefCollision(BriefRefused):
    """Another row's stem names the same file on macOS (`records._file_key`); nothing was written."""


#: What starts the line a render adds as the last frontmatter line.
HASH_LINE = "mirror-hash:"

#: Room for the `mirror-hash` line a render adds: a copy of a row at `MAX_REPORT` still imports.
HASH_ROOM = len(f"{HASH_LINE} {'0' * 64}\n")


def hashed(content: str) -> str:
    """`content` with `mirror-hash: <sha256 of content>` as its last frontmatter line: the copy's mark.

    `unhashed` of the result is `content` again.
    """
    lines = content.split("\n")
    end = _closing(lines)
    if end is None:
        raise BriefRefused("it opens no frontmatter, so there is no place for its mirror-hash")
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    return "\n".join([*lines[:end], f"{HASH_LINE} {digest}", *lines[end:]])


def unhashed(text: str) -> tuple[str, str | None]:
    """`text` without its frontmatter's `mirror-hash` line, and that line's value; `(text, None)` with none."""
    lines = text.split("\n")
    for index in range(1, _closing(lines) or 1):
        if lines[index].startswith(HASH_LINE):
            return "\n".join(lines[:index] + lines[index + 1:]), lines[index][len(HASH_LINE):].strip()
    return text, None


def hash_holds(text: str) -> bool | None:
    """Whether a file's `mirror-hash` is its own content's: True for a copy the render wrote, None with no hash.

    False is a file changed since it was written: a hand edit, which no render overwrites.
    """
    rest, value = unhashed(text)
    return None if value is None else hashlib.sha256(rest.encode("utf-8")).hexdigest() == value


def _closing(lines: list[str]) -> int | None:
    """The index of the line that closes the frontmatter, or None when the text opens none."""
    if not lines or lines[0] != "---":
        return None
    return next((index for index in range(1, len(lines)) if lines[index] == "---"), None)


def read_draft(path: Path, *, room: int = 0) -> tuple[str, str]:
    """`(stem, text)` of a draft or note, or `BriefUnusable` naming the rule it breaks.

    `room` is the bytes allowed over `MAX_REPORT`: an import reads a copy
    with its hash line, and `counts` holds the text without it to the limit.
    """
    path = Path(path)
    if path.suffix != ".md":
        raise BriefUnusable(f"{path.name}: the file name must be `<YYYY-MM-DD> - <Series>.md`")
    with path.open("rb") as stream:
        data = stream.read(MAX_REPORT + room + 1)
    if len(data) > MAX_REPORT + room:
        raise BriefUnusable(f"{path.name}: over {MAX_REPORT} bytes")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise BriefUnusable(f"{path.name}: not UTF-8 ({error.reason} at byte {error.start})") from None
    counts(path.stem, unhashed(text)[0] if room else text)
    return path.stem, text


def counts(stem: str, text: str) -> dict[str, Any]:
    """The row's `fields.brief` but `at`, or `BriefUnusable`: a stem, a day that exists, frontmatter, a size."""
    found = STEM.fullmatch(stem) if isinstance(stem, str) else None
    try:
        day = datetime.date.fromisoformat(found[1]).isoformat() if found else None
    except ValueError:
        day = None
    if found is None or day is None or "/" in stem or "\\" in stem:
        raise BriefUnusable(f"{stem}: the file name must be `<YYYY-MM-DD> - <Series>.md`, with a day that exists "
                            f"and no / or \\ in the series")
    if not isinstance(text, str) or len(text.encode("utf-8")) > MAX_REPORT:
        raise BriefUnusable(f"{stem}: the text must be at most {MAX_REPORT} bytes")
    lines = text.split("\n")
    end = _closing(lines)
    if end is None:
        raise BriefUnusable(f"{stem}: the text must open with frontmatter between two `---` lines")
    body = " ".join("\n".join(lines[end + 1:]).split())
    topics = signal_topics(lines[1:end])
    return {"series": found[2], "day": day, "words": len(body.split()), "lead": body[:LEAD],
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            **({} if topics is None else {"signal_topics": topics})}


#: A frontmatter `signal-topics:` line, and the value after it.
SIGNAL_TOPICS = re.compile(r"signal-topics:(.*)")


def signal_topics(frontmatter: list[str]) -> list[str] | None:
    """The `signal-topics` slugs of `frontmatter`'s lines, in order, once each; None with no such key.

    The routines write a block list (`  - <slug>` lines). A flow list
    (`[a, b]`), one bare slug and an empty value are read too; a YAML
    comment, a blank line and quotes are dropped.
    """
    for index, line in enumerate(frontmatter):
        found = SIGNAL_TOPICS.fullmatch(line)
        if found is None:
            continue
        value = _uncommented(found[1])
        if value.startswith("[") and value.endswith("]"):
            items = value[1:-1].split(",")
        elif value:
            items = [value]
        else:
            items = []
            for item in frontmatter[index + 1:]:
                if not _uncommented(item):
                    continue  # a blank or comment line sits inside a YAML list
                listed = re.fullmatch(r"\s+- (.*)|- (.*)", item)
                if listed is None:
                    break
                items.append(listed[1] if listed[1] is not None else listed[2])
        slugs = (_uncommented(item).strip("'\"") for item in items)
        return list(dict.fromkeys(slug for slug in slugs if slug))
    return None


def _uncommented(value: str) -> str:
    """`value` without a YAML comment (` #` on) and surrounding spaces."""
    return re.sub(r"(^|\s)#.*", "", value).strip()


def add(connection: sqlite3.Connection, stem: str, text: str, *, repo: str, who: str,
        mode: str | None = None, at: str | None = None) -> dict[str, Any]:
    """File one brief: `filed`, `unchanged`, `extended` or `replaced`, else `BriefConflict`.

    `repo` is the registered checkout that owns it, for a new row. `mode` is
    None, `extend` or `replace`. `at` is when it was first filed, now unless
    an import gives the note's time. A row's `at` never changes. Either
    replacing mode writes `body`, `fields` and one `comment` note in one
    transaction.
    """
    who = _text(who, "who")
    if mode not in (None, "extend", "replace"):
        raise BriefRefused(f"mode must be extend, replace or nothing, not {mode!r}")
    brief = counts(stem, text)
    with transaction(connection):
        row = item_by_external(connection, SOURCE, stem)
        if row is None:
            _refuse_collision(connection, stem)
            owner = repos.row_for(connection, repo)
            if owner is None:
                raise BriefRefused(f"{repo} is not a registered repository; register it with `sd db repo add`")
            stamp = at or now()
            item = create_item(connection, kind="report", title=stem, status="done", repo=owner["path"],
                               source=SOURCE, external_id=stem, created_at=stamp, session=who,
                               fields={"attention": False, "brief": {**brief, "at": stamp}}, body={"text": text})
            result = "filed"
        else:
            item = row["id"]
            held = json.loads(row["body"] or "{}").get("text")
            fields = json.loads(row["fields"] or "{}")
            old = fields.get("brief") or {}
            if held == text:
                result = "unchanged"
            elif mode is None:
                raise BriefConflict(f"{stem}: the row holds other text; show the brief to read it, and only a "
                                    f"replace takes the file over it")
            elif mode == "extend" and not (isinstance(held, str) and text.startswith(held)):
                raise BriefConflict(f"{stem}: the draft is not the row's text with more after it, so --extend "
                                    f"leaves the row; show the brief to read it")
            else:
                result = "extended" if mode == "extend" else "replaced"
                fields["brief"] = {**brief, "at": old.get("at") or now()}
                set_item_fields(connection, item, fields=fields, body={"text": text})
                add_note(connection, item, "comment",
                         f"Brief replaced by {who}: {old.get('words', '?')} -> {brief['words']} words", session=who)
    return _answer(connection, item, result)


def _refuse_collision(connection: sqlite3.Connection, stem: str) -> None:
    """A stem is one vault file name: macOS ignores case and Unicode form, so a second spelling is refused."""
    key = _file_key(stem)
    for row in connection.execute("SELECT id, external_id FROM item WHERE source = ?", (SOURCE,)):
        if _file_key(row["external_id"] or "") == key:
            raise BriefCollision(f"{stem}: brief {row['external_id']} (item {row['id']}) has the same file name "
                                 f"on macOS, which ignores case and Unicode form; file it under that stem")


def _answer(connection: sqlite3.Connection, item: int, result: str) -> dict[str, Any]:
    """What `add` reports, read after its commit."""
    row = item_state(connection, item)["item"]
    return {"result": result, "item": item, "stem": row["title"], **json.loads(row["fields"])["brief"]}


#: How many briefs `sd reports brief list` prints; past it the verb says more exist (sd:10638).
LIST_LIMIT = 200


def rows(connection: sqlite3.Connection, *, series: str | None = None, since: str | None = None,
         limit: int = LIST_LIMIT) -> list[dict[str, Any]]:
    """Briefs newest first, by day then first filing, without their text: what a list or a page shows."""
    query = ("SELECT id, title, repo, created_at, updated_at, fields FROM item WHERE source = ? AND kind = 'report'")
    values: list[Any] = [SOURCE]
    if series is not None:
        query += " AND json_extract(fields, '$.brief.series') = ?"
        values.append(series)
    if since is not None:
        query += " AND json_extract(fields, '$.brief.day') >= ?"
        values.append(since)
    query += (" ORDER BY json_extract(fields, '$.brief.day') DESC, json_extract(fields, '$.brief.at') DESC, id DESC"
              " LIMIT ?")
    values.append(max(1, int(limit)))
    found = []
    for row in connection.execute(query, values):
        out = dict(row)
        fields = json.loads(out.pop("fields") or "{}")
        out["brief"] = fields.get("brief") or {}
        out["new"] = is_new(fields)
        found.append(out)
    return found


#: The `fields` key of a brief's read mark.
READ = "read"


def is_new(fields: dict) -> bool:
    """True while no read mark holds the brief's current text (its sha256)."""
    mark = fields.get(READ)
    brief = fields.get("brief") or {}
    return not (isinstance(mark, dict) and mark.get("sha256") and mark.get("sha256") == brief.get("sha256"))


def mark_read(connection: sqlite3.Connection, items: list[int], *, who: str,
              seen: dict[int, str] | None = None) -> dict[str, Any]:
    """Mark each brief read, in one transaction; `{"marked": [ids], "already": [ids], "changed": [ids]}`.

    Every id must be a brief row, or nothing is written. A brief read already at its text is left as it is.
    `seen` names, for each id, the sha256 of the text the reader showed: a brief whose text has moved since is
    `changed` and keeps no mark, so a mark never covers text no one saw. Without it the mark is at the text this
    call reads, for a caller that shows nothing first.
    """
    who = _text(who, "who")
    if not isinstance(items, list) or not items or not all(type(i) is int and i > 0 for i in items):
        raise BriefRefused("send one or more brief item ids")
    if seen is not None and (not isinstance(seen, dict) or set(seen) != set(items)
                             or not all(isinstance(v, str) and v for v in seen.values())):
        raise BriefRefused("send the sha256 each brief was read at")
    marked, already, changed = [], [], []
    with transaction(connection):
        for item in dict.fromkeys(items):
            row = connection.execute("SELECT fields FROM item WHERE id = ? AND source = ? AND kind = 'report'",
                                     (item, SOURCE)).fetchone()
            if row is None:
                raise BriefRefused(f"sd:{item} is not a brief")
            fields = json.loads(row["fields"] or "{}")
            if seen is not None and seen[item] != (fields.get("brief") or {}).get("sha256"):
                changed.append(item)
                continue
            if not is_new(fields):
                already.append(item)
                continue
            fields[READ] = {"at": now(), "sha256": (fields.get("brief") or {}).get("sha256")}
            set_item_fields(connection, item, fields=fields)
            marked.append(item)
    return {"marked": marked, "already": already, "changed": changed}


def _held(connection: sqlite3.Connection, stem: str) -> str | None:
    """The sha256 the stem's row holds, read back; None when it has no row."""
    row = item_by_external(connection, SOURCE, stem)
    return None if row is None else json.loads(row["fields"] or "{}").get("brief", {}).get("sha256")


def show(connection: sqlite3.Connection, stem: str) -> str:
    """The stored Markdown of one brief."""
    row = item_by_external(connection, SOURCE, stem)
    if row is None:
        raise MissingItem(f"no brief has the stem {stem!r}")
    return str(json.loads(row["body"] or "{}").get("text", ""))


def import_folder(connection: sqlite3.Connection, folder: Path, *, repo: str, who: str,
                  replace: list[str] | tuple[str, ...] = ()) -> dict[str, Any]:
    """File each `*.md` in `folder`, each in its own transaction, and read them back.

    The `mirror-hash` line a render added is stripped first, so a copy that
    equals its row is `unchanged`. A missing stem is filed, with the note's
    modification time as `at`. A stem whose row differs is a conflict, kept
    as the row holds it and listed with what its copy is, unless it is named
    in `replace`. A file that is not a brief is refused by name and left.
    `verified` is the count read back with each row's sha256 the note's, or
    None when any conflict or mismatch is left. Renders nothing.
    """
    folder = Path(folder)
    if not folder.is_dir():
        raise BriefUnusable(f"{folder} is not a folder")
    notes = sorted(folder.glob("*.md"))
    stems = {_file_key(path.stem) for path in notes}
    wanted = {_file_key(stem) for stem in replace}
    unknown = sorted(stem for stem in replace if _file_key(stem) not in stems)
    if unknown:
        raise BriefUnusable(f"--replace names {', '.join(unknown)}, which has no note in {folder}; "
                            f"name each stem as its note is called")
    result: dict[str, Any] = {"filed": [], "unchanged": 0, "replaced": [], "conflicts": [], "refused": [],
                              "verified": None}
    taken: dict[str, str] = {}
    for path in notes:
        try:
            stem, held = read_draft(path, room=HASH_ROOM)
            text, _ = unhashed(held)
        except BriefUnusable as refusal:
            result["refused"].append({"name": path.name, "reason": str(refusal)})
            continue
        stamp = datetime.datetime.fromtimestamp(path.stat().st_mtime, datetime.UTC).isoformat(timespec="seconds")
        try:
            done = add(connection, stem, text, repo=repo, who=who, at=stamp,
                       mode="replace" if _file_key(stem) in wanted else None)
        except BriefCollision as refusal:
            result["refused"].append({"name": path.name, "reason": str(refusal)})
            continue
        except BriefConflict:
            result["conflicts"].append({"stem": stem, "copy": COPY[hash_holds(held)]})
            continue
        if done["result"] == "filed":
            result["filed"].append(stem)
        elif done["result"] == "replaced":
            result["replaced"].append(stem)
        else:
            result["unchanged"] += 1
        taken[stem] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    matched = sum(1 for stem, digest in taken.items() if _held(connection, stem) == digest)
    if not result["conflicts"] and matched == len(taken):
        result["verified"] = matched
    return result
