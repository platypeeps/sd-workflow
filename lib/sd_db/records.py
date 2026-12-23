"""Vault base rows, read and written once the database is their source (sd:3973).

Five Obsidian bases landed in `item` through the vault import, since removed
(sd:4627): kind `idea`, `source` `vault`, the plugin kind in `fields.kind`, the
ladder word in `stage`. These functions are how a row changes. The rows are
the only home: the vault holds no base notes (sd:5133) and no base pages
(sd:11254).

**The plugin owns the rules.** `rules_for(kind)` reads them from the pack's
plugin list, which validated them: the kind's fields, its stage graph, its
floors and unique fields, its human-only stages and protected fields, and
the `workflow` map from each ladder word to an item status.
A second validator here would be a copy of the pack's rules in another file.
The pack's `db` driver enforces `human-only` and `protected-fields` for
agents; the dashboard is the operator and may make those moves, so these
functions leave both to their callers. `move_approved` is the one way an
agent makes a human-only move: for the rows a question lists, once the
operator approved it on the dashboard (pack sd:14364).

**A row moves by stage.** `edit_row` sets `stage` and the status the map
gives it, writes a `comment` note `Stage <from> -> <to> by <who>`, and calls
`_transition` when the status changes, as `writing.change_stage` does. The
public status writers refuse a vault row (`writes.refuse_base_status`).

**Bodies are stored verbatim.** Nothing reads, strips or rewrites a body
line: every write here stores the body as given.

**Each write is one transaction.** The row, its notes and its status change
commit together or not at all, so a stopped write leaves nothing to finish.

**A learning row can move to a Documents view (pack sd:6262).** `plan_documents`
is the match list, `move_documents` writes `fields.document-type` (`books` or
`videos`) for the plan the operator saw, and `return_documents` takes it off.
The field is the row's, not the kind's, so `edit_row` keeps it and never sets
it. A moved row leaves Tasks and Today (`reads.NOT_A_DOCUMENT`).

**Only the `db` driver writes.** A plugin list that still reports the removed
`vault` driver (an older installed pack) makes both writers refuse.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import math
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from .database import transaction
from .reads import DOCUMENT_TYPE, document_view
from .repos import row_for
from .sources import MigrationRefused
from .sources.vault import DUE, NOT_FIELDS, SOURCE, plugin_entries
from .workflow import MissingItem, WorkflowError, _checked_state, _text, item_state
from .writes import (
    MARKED,
    _transition,
    add_note,
    create_item,
    parse,
    set_item_fields,
)

#: Keys a caller may not set in `fields`: `status` is `stage`, `mirror-hash`
#: was the retired note mirror's, `kind` is the declared kind.
RESERVED_FIELDS = NOT_FIELDS | {"kind"}


class RecordRefused(WorkflowError):
    """A base row write the kind's rules do not allow, or one whose rules are unknown."""


@dataclass(frozen=True)
class Rules:
    """One kind's rules, as the pack's plugin list reports them."""

    kind: str
    prefix: str
    driver: str
    #: The `workflow` map: ladder word -> item status.
    stages: dict[str, str]
    fields: tuple[str, ...]
    initial: str
    #: The stage graph, or None: a kind with no `transitions` moves freely.
    transitions: dict[str, list[str]] | None
    human_only: dict[str, str]
    protected: tuple[str, ...]
    unique: tuple[str, ...]
    floor: dict[str, float]
    #: The field the `workflow` block names as the due date, or None.
    due: str | None = None


# ---------------------------------------------------------------- rules


def rules_for(kind: str, *, home: Path | str, environ: dict[str, str] | None = None,
              entries: list[dict[str, Any]] | None = None) -> Rules:
    """The rules of `kind`, from the installed pack's plugin list, or a refusal.

    `entries` is that list already read, else the pack is asked. Every
    answer short of one readable plugin declaring the kind with its rules
    refuses: an unreadable manifest or a pack that reports no rules is an
    unknown, not a kind without rules.
    """
    if entries is None:
        try:
            entries = plugin_entries(home=home, environ=environ)
        except MigrationRefused as error:
            raise RecordRefused(str(error)) from None
    found = [entry for entry in entries if kind in (entry.get("workflow") or {})]
    _refuse_unreadable(entries, f"the rules of kind {kind!r}")
    if len(found) != 1:
        raise RecordRefused(f"{len(found)} registered plugins declare a `workflow` for kind {kind!r}; "
                            f"a base row needs exactly one")
    entry = found[0]
    declared = (entry.get("rules") or {}).get(kind)
    if not isinstance(declared, dict):
        raise RecordRefused(f"the installed pack reports no `rules` for kind {kind!r}; "
                            f"it predates the `db` store driver, so install a newer pack")
    store = entry.get("store") or {}
    try:
        return Rules(
            kind=kind, prefix=str(entry["prefix"]), driver=str(store["driver"]),
            stages=dict(entry["workflow"][kind]["status"]),
            fields=tuple(declared["fields"]), initial=str(declared["initial-status"]),
            transitions=declared.get("transitions"), human_only=dict(declared.get("human-only") or {}),
            protected=tuple(declared.get("protected-fields") or ()),
            unique=tuple(declared.get("unique-fields") or ()), floor=dict(declared.get("floor") or {}),
            due=entry["workflow"][kind].get("due-field"),
        )
    except (KeyError, TypeError, ValueError) as error:
        raise RecordRefused(f"the pack's rules for kind {kind!r} are missing {error}") from None


def _refuse_unreadable(entries: list[dict[str, Any]], what: str) -> None:
    """Any plugin the pack could not read may declare a kind, so `what` is unknown."""
    for entry in entries:
        problem = entry.get("manifestError") or entry.get("dashboardError") or (
            None if entry.get("readable") else entry.get("why") or "unreadable")
        if problem:
            raise RecordRefused(f"the plugin at {entry.get('root')} cannot be read, so {what} "
                                f"cannot be known: {problem}")


# ---------------------------------------------------------------- reads


def list_rows(connection: sqlite3.Connection, kind: str | None = None, *,
              stage: str | None = None) -> list[dict[str, Any]]:
    """The base rows, of one kind and one stage when given, oldest first."""
    query, values = "SELECT * FROM item WHERE source = ?", [SOURCE]
    if kind is not None:
        query += " AND json_extract(fields, '$.kind') = ?"
        values.append(kind)
    if stage is not None:
        query += " AND stage = ?"
        values.append(stage)
    return [_read(dict(row)) for row in connection.execute(query + " ORDER BY id", values)]


def get_row(connection: sqlite3.Connection, item: int | None = None, *, kind: str | None = None,
            title: str | None = None) -> dict[str, Any]:
    """One base row with its `revision`: by id, or by kind and file title.

    The file title is the stem of the row's path, the name a wikilink and the
    store verbs use, compared as macOS compares file names (`_file_key`); two
    rows of one kind with that stem refuse as ambiguous.
    """
    if item is None:
        if kind is None or title is None:
            raise RecordRefused("name a base row by its id, or by its kind and title")
        held = [row["id"] for row in list_rows(connection, kind)
                if _file_key(PurePosixPath(row["path"] or "").stem) == _file_key(title)]
        if not held:
            raise MissingItem(f"no {kind} row has the title {title!r}")
        if len(held) > 1:
            raise RecordRefused(f"{len(held)} {kind} rows have the title {title!r}: items {held}")
        item = held[0]
    state = item_state(connection, item)
    if state["item"]["source"] != SOURCE:
        raise RecordRefused(f"item {item} is not a base row from the vault")
    return {**_read(state["item"]), "revision": state["revision"]}


def _read(row: dict[str, Any]) -> dict[str, Any]:
    """A row with `fields` as a mapping and `body` as its Markdown."""
    return {**row, "fields": json.loads(row["fields"] or "{}"),
            "body": json.loads(row["body"] or "{}").get("markdown", "")}


# ---------------------------------------------------------------- writes


def add_row(connection: sqlite3.Connection, rules: Rules, *, title: str, who: str,
            fields: dict[str, Any] | None = None, body: str = "", stage: str | None = None,
            repo: str | None = None) -> dict[str, Any]:
    """A new base row at path `<kind>/<title>.md`, at the kind's initial stage unless `stage` is given.

    `stage` other than the initial one must be a move the graph allows from
    it. Every floored field must be given. The body is stored as given.
    `repo` files the row under that checkout when it is a registered repository, as `sd store` gives
    it the plugin's (sd:15029); an unregistered one leaves the row with none, as before.
    """
    who = _text(who, "who")
    _refuse_removed_driver(rules)
    values = _checked_fields(rules, fields or {})
    if "dateCreated" in rules.fields and not values.get("dateCreated"):
        # Every imported row carries it, and the page shows it.
        values["dateCreated"] = datetime.date.today().isoformat()
    for name in rules.floor:
        _refuse_below_floor(rules, name, values.get(name))
    stage = rules.initial if stage is None else stage
    _refuse_move(rules, rules.initial, stage)
    if not isinstance(body, str):
        raise RecordRefused("body must be Markdown text")
    title = _file_title(title)
    dates = _dates(rules, values)
    # The path is the row's name, no file: the stem is the title the store verbs and wikilinks use.
    path = f"{rules.kind}/{title}.md"
    identity = f"{rules.kind}:{path}"
    with transaction(connection):
        _refuse_taken(connection, path)
        _refuse_duplicate(connection, rules, values, skip=None)
        owner = row_for(connection, repo) if repo else None
        repo = str(owner["path"]) if owner is not None else None
        item = create_item(connection, kind="idea", title=title, status=rules.stages[stage], repo=repo,
                           source=SOURCE, external_id=identity, path=path, stage=stage,
                           fields={**values, "kind": rules.kind}, body={"markdown": body}, session=who,
                           due=dates.get("due"), created_at=dates.get("created_at"))
        return get_row(connection, item)


def edit_row(connection: sqlite3.Connection, item: int, rules: Rules, *, revision: str, who: str,
             stage: str | None = None, fields: dict[str, Any] | None = None,
             body: str | None = None) -> dict[str, Any]:
    """Move a base row's stage, set its fields, or replace its body, at `revision`.

    A stage move sets the mapped status through `_transition` and writes a
    `comment` note; a field or body change writes one too. A body change
    first notes the body it replaced, verbatim, so the history stays in sd
    (sd:11253). A write that changes nothing writes nothing.
    """
    who = _text(who, "who")
    if not isinstance(revision, str):
        raise RecordRefused("an edit names the revision it was based on")
    _refuse_removed_driver(rules)
    changes = _checked_fields(rules, fields or {})
    for name, value in changes.items():
        if name in rules.floor:
            _refuse_below_floor(rules, name, value)
    if body is not None and not isinstance(body, str):
        raise RecordRefused("body must be Markdown text")
    with transaction(connection):
        row = _checked_state(connection, item, revision)["item"]
        held = json.loads(row["fields"] or "{}")
        if row["source"] != SOURCE or held.get("kind") != rules.kind:
            raise RecordRefused(f"item {item} is not a {rules.kind} row from the vault")
        current, target = row["stage"], row["stage"] if stage is None else stage
        if target != current:
            _refuse_move(rules, current, target)
        _refuse_duplicate(connection, rules, changes, skip=item)
        columns: dict[str, Any] = {"stage": target} if target != current else {}
        set_names = sorted(name for name in changes if name not in held or held[name] != changes[name])
        if set_names:
            columns.update(fields={**held, **changes}, **_dates(rules, {name: changes[name] for name in set_names}))
        replaced = json.loads(row["body"] or "{}").get("markdown")
        if body is not None and body != replaced:
            columns["body"] = {"markdown": body}
            set_names.append("body")
        if not columns:
            return get_row(connection, item)
        set_item_fields(connection, item, **columns)
        if target != current:
            add_note(connection, item, "comment", f"Stage {current} -> {target} by {who}", session=who)
        if "body" in columns and replaced:
            # The history a body edit leaves (sd:11253): the text it replaced, verbatim.
            add_note(connection, item, "comment", f"Old body, before the edit by {who}:\n\n{replaced}", session=who)
        if set_names:
            add_note(connection, item, "comment", f"Set {', '.join(set_names)} by {who}", session=who)
        if target != current and rules.stages[target] != row["status"]:
            _transition(connection, item, rules.stages[target], who=who, reason=f"stage {current} -> {target}")
        return get_row(connection, item)


#: The session the dashboard writes an answer under; no `sd` verb may write as it (`sd_work.run`).
DASHBOARD = "dashboard"
#: A listed row: its id and the first 16 digits of the revision it was read at, as `4591@0123456789abcdef`.
_LISTED = r"(?:sd:)?[0-9]{1,18}@[0-9a-f]{16}"
#: One line of an approval question: `Move to <stage>: <row>, <row>`. A line that only starts so refuses the list.
MOVE_LINE = re.compile(rf"Move to ([^:]+): *({_LISTED}(?: *, *{_LISTED})*)", re.ASCII)
MOVE_SHAPE = "`Move to <stage>: <id>@<first 16 digits of its revision>, ...`"


def move_approved(connection: sqlite3.Connection, items: Iterable[int], rules: Rules, *, approval: int, stage: str,
                  who: str, session: str) -> list[int]:
    """Move each of `items` to `stage` under approval question `approval`; the ids that moved (pack sd:14364).

    The approval is a `question` note that lists the rows and their stage (`MOVE_SHAPE`, one line per stage), and
    that the operator answered `Approve` on the dashboard. A row moves only when the list names it for `stage`, it
    is still at the revision the list names, and this approval has not moved it before. The revision covers the row
    and every note on it, so no change needs a trace of its own. One transaction: one refused row, and no row moves.
    The caller still refuses protected fields; `edit_row` keeps the stage graph.
    """
    with transaction(connection):
        host, asked, ruling = _approval(connection, approval)
        listed = _listed_moves(asked)
        marker = f"Moved under approval note #{approval} "
        revisions, refused = {}, []
        for item in dict.fromkeys(items):
            approved, read_at = listed.get(item, (None, ""))
            if approved != stage:
                refused.append(f"sd:{item} is approved for {approved!r}, not {stage!r}" if approved
                               else f"sd:{item} is not in its list")
                continue
            state = item_state(connection, item)
            if any(note["body"].startswith(marker) for note in state["notes"]):
                refused.append(f"approval note #{approval} already moved it: sd:{item}")
            elif not state["revision"].startswith(read_at):
                # The question's own note moved its host's revision (sd:15361): name the cause, not a change.
                refused.append(f"sd:{item} changed since the question read it" + (
                    f": the question sits on sd:{item}, which it lists: file it on another item, as a note on a "
                    f"row changes its revision" if item == host else ""))
            revisions[item] = state["revision"]
        if refused:
            raise RecordRefused(f"approval note #{approval} moves nothing: {'; '.join(refused)}")
        moved = []
        for item, revision in revisions.items():
            if edit_row(connection, item, rules, revision=revision, who=who, stage=stage)["revision"] == revision:
                continue
            add_note(connection, item, "comment", f"{marker}on sd:{host}, answered on the dashboard in note "
                                                  f"#{ruling}; run by {session}", session=session)
            moved.append(item)
        return moved


def _approval(connection: sqlite3.Connection, approval: int) -> tuple[int, str, int]:
    """The item, the question's text and the ruling's id of an approval the operator gave, or a refusal."""
    from .needs_sweep import UNDONE  # noqa: PLC0415 - as workflow reads it
    asked = None
    if 0 < approval < 2 ** 63:
        asked = connection.execute("SELECT * FROM note WHERE id = ? AND kind = 'question'", (approval,)).fetchone()
    if asked is None:
        raise RecordRefused(f"note {approval} is not a question, so it approves nothing")
    notes = connection.execute("SELECT * FROM note WHERE item = ? AND kind = 'decision' AND id > ? ORDER BY id",
                               (asked["item"], approval)).fetchall()
    rulings = [note for note in notes if _rules_on(note, approval)]
    if not rulings or asked["resolved_at"] is None:
        raise RecordRefused(f"approval note #{approval} has no answer: the operator answers it on the dashboard")
    ruling = rulings[-1]
    if ruling["session"] != DASHBOARD or ruling["harness_session"]:
        raise RecordRefused(f"note #{ruling['id']} answers approval note #{approval}, and it is not the operator's "
                            f"dashboard answer")
    if any((undone := UNDONE.match(note["body"])) and str(ruling["id"]) in undone.groups()[:2] for note in notes):
        raise RecordRefused(f"the answer to approval note #{approval}, note #{ruling['id']}, was reversed")
    option = ruling["body"].split(": ", 1)[1]
    if option not in parse(asked["body"])[1] or MARKED.sub("", option).strip().casefold() != "approve":
        raise RecordRefused(f"the operator answered {option!r} to note #{approval}, not its option 'Approve'")
    return asked["item"], asked["body"], ruling["id"]


def _rules_on(note: Any, question: int) -> bool:
    """Whether `note` is a ruling on `question`, as the dashboard and `sd task note --answers` write one."""
    return note["kind"] == "decision" and note["body"].startswith(f"Ruling on note #{question}: ")


def _listed_moves(body: str) -> dict[int, tuple[str, str]]:
    """Each row an approval question lists, with its stage and revision. A line that does not read whole refuses
    the list."""
    listed: dict[int, tuple[str, str]] = {}
    for line in map(str.strip, parse(body)[0].splitlines()):
        if not line.casefold().startswith("move to "):
            continue
        found = MOVE_LINE.fullmatch(line)
        if found is None:
            raise RecordRefused(f"the approval line {line!r} does not read as {MOVE_SHAPE}")
        for part in found[2].split(","):
            name, read_at = part.strip().removeprefix("sd:").split("@")
            if int(name) in listed:
                raise RecordRefused(f"the approval lists sd:{int(name)} twice")
            listed[int(name)] = (found[1].strip(), read_at)
    if not listed:
        raise RecordRefused(f"the approval lists no rows: give it one line per stage, {MOVE_SHAPE}")
    return listed


def _refuse_removed_driver(rules: Rules) -> None:
    """A plugin list from an older installed pack can still report `vault`; the library writes only `db`."""
    if rules.driver != "db":
        raise RecordRefused(f"plugin {rules.prefix}'s `store.driver` is {rules.driver!r}, which was removed "
                            f"(sd:4627): set it to \"db\" and install a newer pack before writing "
                            f"{rules.kind} rows")


def _checked_fields(rules: Rules, fields: dict[str, Any]) -> dict[str, Any]:
    """`fields` when every key is declared and every value is frontmatter-shaped."""
    if not isinstance(fields, dict):
        raise RecordRefused("fields must be a mapping of field names to values")
    for name, value in fields.items():
        if name == "status":
            raise RecordRefused(f"a {rules.kind} row's status field is its stage; move the stage instead")
        if name in RESERVED_FIELDS or name not in rules.fields:
            raise RecordRefused(f"kind {rules.kind!r} declares no field {name!r} "
                                f"(it declares {', '.join(rules.fields)})")
        if not (value is None or _line(value) or (isinstance(value, list) and all(_line(v) for v in value))):
            raise RecordRefused(f"field {name!r} holds {value!r}; a field is one line of text, "
                                f"a list of them, or empty")
    return dict(fields)


def _dates(rules: Rules, values: dict[str, Any]) -> dict[str, Any]:
    """`due` and `created_at` from the fields given, as the import derives them from a note.

    The declared due field is `YYYY-MM-DD` or empty; `dateCreated`, when it
    holds text, is the row's `created_at` verbatim.
    """
    found: dict[str, Any] = {}
    if rules.due is not None and rules.due in values:
        value = values[rules.due]
        due = value.strip() if isinstance(value, str) else value
        try:
            if due and not (isinstance(due, str) and DUE.fullmatch(due) and datetime.date.fromisoformat(due)):
                raise ValueError(due)
        except ValueError:
            raise RecordRefused(f"plugin {rules.prefix} declares {rules.due!r} as the due date of "
                                f"{rules.kind}, and {value!r} is not YYYY-MM-DD") from None
        found["due"] = due or None
    created = values.get("dateCreated")
    if isinstance(created, str) and created.strip():
        found["created_at"] = created.strip()
    return found


def _line(value: Any) -> bool:
    return isinstance(value, str) and not any(ord(char) < 32 or ord(char) == 127 for char in value)


def _refuse_below_floor(rules: Rules, name: str, value: Any) -> None:
    """`floor`, on the value the row will hold; an absent or non-number value refuses."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise RecordRefused(f"`floor` bounds {name!r}, so its value must be a number, not {value!r}") from None
    if not math.isfinite(number) or number < rules.floor[name]:
        raise RecordRefused(f"`floor` puts {name!r} at {rules.floor[name]} or above; {value!r} is not")


def _refuse_move(rules: Rules, current: str, target: str) -> None:
    if target not in rules.stages:
        raise RecordRefused(f"plugin {rules.prefix}'s `workflow` map names no stage {target!r} for "
                            f"{rules.kind} (it names {', '.join(rules.stages)})")
    if rules.transitions is None or current == target:
        return
    allowed = rules.transitions.get(current, [])
    if target not in allowed:
        raise RecordRefused(f"`transitions` allows {current!r} -> {', '.join(sorted(allowed)) or 'nothing'}; "
                            f"{target!r} is not among them")


def _file_title(title: Any) -> str:
    """A title that names one file directly in the base folder."""
    title = _text(title, "title")
    if not _line(title) or "/" in title or "\\" in title or title.startswith("."):
        raise RecordRefused(f"title {title!r} must name one file: one line, no slash, no leading dot")
    return title


def _file_key(name: str) -> str:
    """A file name as macOS compares it: one Unicode normalization, and case ignored.

    `Café.md` composed and decomposed, or in another case, is one file there.
    """
    return unicodedata.normalize("NFC", name).casefold()


def _refuse_taken(connection: sqlite3.Connection, path: str) -> None:
    """A row's file name is one vault-wide wikilink target, compared by `_file_key`."""
    name = _file_key(PurePosixPath(path).name)
    for row in connection.execute("SELECT id, path FROM item WHERE source = ?", (SOURCE,)):
        if _file_key(PurePosixPath(row["path"] or "").name) == name:
            raise RecordRefused(f"item {row['id']} already has the file name {PurePosixPath(path).name!r} "
                                f"at {row['path']}; titles share one namespace across the vault")


def _refuse_duplicate(connection: sqlite3.Connection, rules: Rules, values: dict[str, Any],
                      *, skip: int | None) -> None:
    """`unique-fields` among the values given, against every other row of the kind as it is now."""
    wanted = {name: values[name] for name in rules.unique if values.get(name)}
    if not wanted:
        return
    for row in list_rows(connection, rules.kind):
        for name, value in wanted.items():
            if row["id"] != skip and row["fields"].get(name) == value:
                raise RecordRefused(f"`unique-fields` declares {name!r} unique and item {row['id']} "
                                    f"already holds {value!r}")


# ---------------------------------------------------------------- documents


#: The Documents views a learning row moves to (pack sd:6262), each with its label.
DOCUMENT_VIEWS = {"books": "Books", "videos": "Videos"}
#: A video note's title: its date, YouTube, the channel and the video's own title. The Videos view reads it too.
VIDEO_TITLE = re.compile(r"^(\d{4}-\d{2}-\d{2}) - YouTube - (.+?) - (.+)$")


@dataclass(frozen=True)
class DocumentMove:
    id: int
    view: str
    title: str


@dataclass(frozen=True)
class DocumentPlan:
    """The match list a dry run prints and a move applies.

    `moves` are the rows to move, videos first, each in id order. `moved` are
    the learning rows already in a view (id, view, title). `skipped` are rows
    titled as a video that are no learning row, which no Documents view reads
    (id, title). `candidates` are the learning books and articles the list does
    not name (id, content-type, title), for the operator to add with `--book`.
    """

    moves: tuple[DocumentMove, ...]
    moved: tuple[tuple[int, str, str], ...]
    skipped: tuple[tuple[int, str], ...]
    candidates: tuple[tuple[int, str, str], ...]

    @property
    def digest(self) -> str:
        """What the operator approved: the ids and their views, so `move_documents` moves that list or nothing."""
        names = json.dumps(sorted([move.id, move.view] for move in self.moves), separators=(",", ":"))
        return hashlib.sha256(names.encode()).hexdigest()[:16]


def plan_documents(connection: sqlite3.Connection, *, books: Iterable[int]) -> DocumentPlan:
    """The match list: learning rows titled as a YouTube video go to Videos, the rows `books` names go to Books.

    Books and articles carry no title to match, so only the operator's list moves one. A `books` id that is no
    learning row refuses the whole plan: the Books view reads learning rows only, so the row would show nowhere.
    """
    listed = list(dict.fromkeys(int(item) for item in books))
    rows = {row["id"]: row for row in list_rows(connection, "learning")}
    stray = [item for item in listed if item not in rows]
    if stray:
        raise RecordRefused(f"item {stray[0]} is not a learning row; the Books view reads learning rows only, "
                            f"so it would show nowhere")
    videos, named, moved, candidates = [], [], [], []
    for item, row in rows.items():
        held = document_view(row["fields"])
        if held:
            moved.append((item, held, row["title"]))
        elif item in listed:
            named.append(DocumentMove(item, "books", row["title"]))
        elif VIDEO_TITLE.match(row["title"] or ""):
            videos.append(DocumentMove(item, "videos", row["title"]))
        elif str(row["fields"].get("content-type") or "").lower() in ("book", "article"):
            candidates.append((item, str(row["fields"]["content-type"]).lower(), row["title"]))
    skipped = tuple((row["id"], row["title"]) for row in connection.execute("SELECT id, title FROM item ORDER BY id")
                    if row["id"] not in rows and VIDEO_TITLE.match(row["title"] or ""))
    return DocumentPlan(tuple(videos + named), tuple(moved), skipped, tuple(candidates))


def move_documents(connection: sqlite3.Connection, *, books: Iterable[int], plan: str,
                   who: str) -> DocumentPlan:
    """Move the rows `plan_documents` lists to their views, when its digest is still `plan`.

    One transaction: the plan is read again inside it, so a row filed or a list changed since the dry run refuses
    and moves nothing, and a write that fails partway rolls every row back. Each row gets `fields.document-type`
    and a `comment` note; its id, notes, stage and status stay.
    """
    with transaction(connection):
        found = plan_documents(connection, books=books)
        if found.digest != plan:
            raise RecordRefused(f"the match list changed since the dry run: plan {plan}, now {found.digest}; "
                                f"run the dry run again and check its list")
        for move in found.moves:
            held = json.loads(connection.execute("SELECT fields FROM item WHERE id = ?", (move.id,)).fetchone()[0])
            set_item_fields(connection, move.id, fields={**held, DOCUMENT_TYPE: move.view})
            add_note(connection, move.id, "comment",
                     f"Moved to Documents > {DOCUMENT_VIEWS[move.view]} by {who} (pack sd:6262): it leaves Tasks "
                     f"and Today; `sd db records documents --undo {move.id}` moves it back", session=who)
    return found


def return_documents(connection: sqlite3.Connection, items: Iterable[int], *, who: str) -> list[int]:
    """Take `items` out of their Documents views, back to Tasks; refuse them all if one is in no view."""
    wanted = list(dict.fromkeys(int(item) for item in items))
    with transaction(connection):
        rows = {row["id"]: row for row in list_rows(connection, "learning")}
        for item in wanted:
            if item not in rows or not document_view(rows[item]["fields"]):
                raise RecordRefused(f"item {item} is in no Documents view; nothing moved back")
        for item in wanted:
            held = dict(rows[item]["fields"])
            view = held.pop(DOCUMENT_TYPE)
            set_item_fields(connection, item, fields=held)
            add_note(connection, item, "comment",
                     f"Moved back from Documents > {DOCUMENT_VIEWS.get(view, view)} by {who} (pack sd:6262)",
                     session=who)
    return wanted
