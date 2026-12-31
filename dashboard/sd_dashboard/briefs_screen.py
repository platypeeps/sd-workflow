"""Briefs: the document behind the default UI's Briefs page (sd:2112, sd:3459).

The page is the built-in plugin `plugins/briefs/` (sd:16354); it holds no rows. It reads one JSON document,
`/api/briefs`, built here by `document`.

**Which briefs.** The routine briefs the workflow database holds: one `item`
row of kind `report` and source `brief` each, read through the pack's
`routine_briefs.rows`, newest first and at most `ROWS`, without their text.
A row is one brief: its stem is the subject and the row's `id`, its series
the source, cut at the first ` · ` (an adversarial review's stem carries its
target and time after one, sd:5064) and folded at a shared `, ` (`_fold`), and `item` the item id, whose page
(`/items/<id>`) renders the whole Markdown. A time is given only when the brief was first filed on its
own day; else `at` is null.

**No vault copy.** The row is the only copy; the vault copies and their heartbeat were removed (sd:11255).

**Where it was published** (sd:5102). Each row's `pub.copies` names the destinations holding a copy, from the item's
`fields.published` and any pending request (`publishing.brief_copies`); `pub.unread` says when the fields were not read.

**Topics** (system sd:5778). `topics` lists the writing plugin's `topic` rows (`records.list_rows`), active
first: each one's slug, stage, the newest line of its `## Memory` section and how many lines it and `## Sources`
hold, None for a section the body lacks. The hub's brief routines rewrite both sections; nothing here writes them.
A row's `topics` is the brief's `signal_topics`, which pack sd:5798 copies into its record; None until it does, so the
page counts such a brief as not recorded, never as quiet. A failed read is `state: error` with its cause.

**New** (sd:11229). A row is `new` while its item holds no read mark at its current text (`routine_briefs.is_new`);
`attention`, the rail badge, counts the new rows of the last `RANGE_DAYS` days, as the page's tally does before a filter
is set, so Mark all read there clears it (sd:16435). POST `/api/briefs/read` `{items}` marks them read (`mark_read`).

**What is not read.** Follow-up flags, missed briefs and each job's cadence come from mail and the weekly digest in
the design. No reader supplies them, so the page shows none (sd:16092); a job that failed is on Jobs. Nothing here writes.
"""

from __future__ import annotations

import datetime
import importlib
import re

from . import publishing

__all__ = ["READ_BYTES", "ROWS", "SOURCE", "document", "rows", "topics"]

#: The most rows the page takes, of every area together (sd:15783); one more is read to know whether the list was cut.
#: shortcut: the newest 1,000 (439 filed by 2026-12-28), page the read in the server once the page says it was cut.
ROWS = 1000
#: The most bytes a POST `/api/briefs/read` may hold: Mark all read sends every new row in one body, and one `{item, sha256}`
#: is under 128 bytes at the longest id. The server's own 64 KB bound refused a list past about 690 (sd:15783).
READ_BYTES = ROWS * 128
#: The days the page shows before Range is set, the day of the read included: briefs.js's `7d`.
RANGE_DAYS = 7
#: The longest lead the page shows, in characters (`routine_briefs.LEAD`).
LEAD = 200
#: Why no brief has a failure, a cadence or an unread state.
SOURCE = "workflow database"

DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
SHA256 = re.compile(r"[0-9a-f]{64}")
#: The topic stages, in the order the Topics page lists them.
STAGES = ("active", "candidate", "parked", "retired")


def _library():
    """`sd_db.routine_briefs`, looked up here so a library without it is the page's error, never an empty page."""
    try:
        return importlib.import_module("sd_db.routine_briefs")
    except ImportError as missing:
        raise ValueError("the installed sd_db has no routine_briefs; install a pack with it") from missing


def read_rows(connection) -> list[dict]:
    return _library().rows(connection, limit=ROWS + 1)


def read_topics(connection) -> list[dict]:
    from sd_db import records

    return records.list_rows(connection, "topic")


def _instant(value) -> datetime.datetime | None:
    """An ISO instant with its zone, in UTC; None for anything else."""
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment.astimezone(datetime.UTC) if moment.tzinfo else None


def _row(raw) -> dict | None:
    """One page row from one library row, or None when the row is not one."""
    if not isinstance(raw, dict) or not isinstance(raw.get("brief"), dict):
        return None
    stem, item, brief = raw.get("title"), raw.get("id"), raw["brief"]
    series, day, words, lead = (brief.get(k) for k in ("series", "day", "words", "lead"))
    at = _instant(brief.get("at"))
    if not all(isinstance(v, str) and v for v in (stem, series)) or not isinstance(item, int) or isinstance(item, bool):
        return None
    if not isinstance(day, str) or not DAY.fullmatch(day) or at is None:
        return None
    if not isinstance(words, int) or isinstance(words, bool) or words < 0 or not isinstance(lead, str):
        return None
    try:  # The shape is not a date: 2026-02-30 matches DAY and is no day.
        datetime.date.fromisoformat(day)
    except ValueError:
        return None
    stamp = at.strftime("%Y-%m-%dT%H:%M:%SZ")
    signal = brief.get("signal_topics")
    signal = signal if isinstance(signal, list) and all(isinstance(t, str) and t for t in signal) else None
    source = series.split(" · ", 1)[0]
    return {"id": stem, "item": item, "subj": stem, "src": source, "series": source, "day": day, "at": stamp if stamp[:10] == day else None,
            "words": words, "lead": lead[:LEAD], "topics": signal, "new": raw.get("new") is True,
            # The text this row was read at: Mark read sends it back, so a brief that grew since stays new.
            "sha256": sha if isinstance(sha := brief.get("sha256"), str) and SHA256.fullmatch(sha) else None}


def _fold(found: list[dict]) -> None:
    """One source per job (operator 2026-12-26, sd:15969): a job that names each file `<Series>, <what>` files a new series
    each time. The text before a row's first `, ` is its `src` when another series of the read is that text or starts
    with it too; a series that shares it with none, or that starts with the `, `, keeps its full name: an empty `src`
    names no source to pick (sd:15996). `series` stays as it was filed."""
    leads: dict[str, set[str]] = {}
    for row in found:
        leads.setdefault(row["series"].split(", ", 1)[0], set()).add(row["series"])
    for row in found:
        lead = row["series"].split(", ", 1)[0]
        if lead and len(leads[lead]) > 1:
            row["src"] = lead


def rows(got: list) -> tuple[list[dict], int]:
    """The page rows, newest first and at most `ROWS`, and how many library rows were not rows."""
    out, bad, seen = [], 0, set()
    for raw in got[:ROWS]:
        row = _row(raw)
        if row is None or row["id"] in seen:
            bad += 1
            continue
        seen.add(row["id"])
        out.append(row)
    _fold(out)
    out.sort(key=lambda r: (r["day"], r["at"] or "", r["item"]), reverse=True)
    return out, bad


def _section(body: str, name: str) -> list[str] | None:
    """The non-blank lines under `## <name>`, list marks dropped, up to the next `# ` or `## ` heading; None when there is
    no such heading. A closing run of `#` is part of the heading, as Markdown reads it."""
    lines, found = None, False
    for line in body.split("\n"):
        heading = re.match(r"(#{1,2})\s+(.*?)(?:\s+#+)?\s*$", line)
        if heading:
            if found:
                break
            found = heading[1] == "##" and heading[2] == name
            lines = [] if found else lines
        elif found and line.strip():
            lines.append(re.sub(r"^\s*[-*]\s+", "", line).strip())
    return lines


def topics(connection, reader=read_topics) -> dict:
    """The Topics page's rows: each topic row's slug, stage, newest `Memory` line and section sizes."""
    try:
        got = reader(connection)
        if not isinstance(got, list):
            raise ValueError("the topic reader returned no list")  # noqa: TRY004 - external document validation
    except Exception as error:  # noqa: BLE001 - a failed read says its cause, never no topics
        return {"state": "error", "reason": str(error) or type(error).__name__, "rows": []}
    out = []
    for raw in got:
        fields, body = raw.get("fields") or {}, raw.get("body") or ""
        memory, sources = _section(body, "Memory"), _section(body, "Sources")
        slug = fields.get("slug") if isinstance(fields, dict) else None
        out.append({"item": raw["id"], "title": raw["title"], "slug": slug if isinstance(slug, str) and slug else None,
                    "stage": raw.get("stage"), "memory": memory[0][:LEAD] if memory else None,
                    "memory_lines": None if memory is None else len(memory),
                    "sources": None if sources is None else len(sources)})
    rank = {stage: i for i, stage in enumerate(STAGES)}
    out.sort(key=lambda row: (rank.get(row["stage"], len(STAGES)), row["title"].casefold()))
    return {"state": "read", "reason": "", "rows": out}


def _publishing(connection, briefs: list[dict], repos: dict) -> None:
    """sd:5102: each row's `pub`: its copies (item `fields.published`, a pending request), its Publish to
    choice (`fields.publish`, ruling note #23223) and what was not read. Unknown is never "published nowhere"."""
    try:
        fields = publishing.item_fields(connection, [brief["item"] for brief in briefs])
        unread = ""
    except Exception as error:  # noqa: BLE001 - fields not read are unknown, never "published nowhere"
        fields, unread = {}, f"where each brief was published was not read: {error}"
    try:
        queue = publishing.kit().QUEUE
    except ImportError as missing:
        queue, unread = None, "; ".join(filter(None, (unread, f"the pack's mirror queue was not read: {missing}")))
    from sd_db import paths

    settings: dict = {}
    for brief in briefs:
        own = fields.get(brief["item"], {})
        repo = repos.get(brief["item"])
        checkout = paths.expand(repo) if isinstance(repo, str) and repo else None
        if checkout is not None and checkout not in settings:
            settings[checkout] = publishing.read_channels(connection, checkout)
        setting, why = settings.get(checkout, (None, "the brief names no repository"))
        queued = publishing.brief_queued(checkout, brief["id"], queue) if checkout is not None else set()
        found = publishing.brief_copies(own.get("published") if isinstance(own.get("published"), dict) else {}, queued)
        brief["pub"] = {**found, "unread": unread, "choice": publishing.brief_choice(own, setting, why)}
        if why and not unread:
            brief["pub"]["choice"]["why"] = why


def read_request(values: dict):
    """The POST `/api/briefs/read` checks: `{items}`, one or more `{item, sha256}`, each brief's id and the sha256 of
    the text the page showed; the marks as a write (sd:11229). A brief whose text moved since is `changed`, not read."""
    items = values.get("items") if isinstance(values, dict) and set(values) == {"items"} else None
    if not isinstance(items, list) or not items or not all(
            isinstance(i, dict) and set(i) == {"item", "sha256"} and type(i["item"]) is int and i["item"] > 0
            and isinstance(i["sha256"], str) and SHA256.fullmatch(i["sha256"]) for i in items):
        raise ValueError("Send each brief's item id and the sha256 it was read at.")
    seen: dict[int, str] = {}
    for one in items:
        if seen.setdefault(one["item"], one["sha256"]) != one["sha256"]:
            raise ValueError(f"sd:{one['item']} is sent at two texts.")
    ids = list(seen)

    def write(connection):
        from sd_db.workflow import WorkflowError

        try:
            return _library().mark_read(connection, ids, who="dashboard", seen=seen)
        except WorkflowError as refused:
            raise ValueError(str(refused)) from None

    return write


def document(connection, *, now: str, reader=read_rows, topic_reader=read_topics) -> dict:
    """The Briefs page's document: the database's brief rows, the topics, and what is not read."""
    from .v2 import part

    found_topics = topics(connection, topic_reader)
    try:
        got = reader(connection)
        if not isinstance(got, list):
            raise ValueError("the brief reader returned no list")  # noqa: TRY004 - external document validation
    except Exception as error:  # noqa: BLE001 - a failed read says its cause, never an empty page
        return {"read": now, "reader": {"state": "error", "reason": str(error) or type(error).__name__, "source": SOURCE,
                                        "total": 0, "shown": 0, "skipped": 0, "capped": False},
                "briefs": [], "topics": found_topics,
                "attention": {"state": "unknown", "n": 0, "what": "briefs not read"}}
    briefs, bad = rows(got)
    for brief in briefs:
        brief["pub"] = None
    held = {raw.get("id"): raw.get("repo") for raw in got if isinstance(raw, dict)}
    for brief in briefs:
        brief["repo"] = held.get(brief["item"])
    if part("Publishing"):
        _publishing(connection, briefs, held)
    capped = len(got) > ROWS
    first = str(datetime.date.fromisoformat(now[:10]) - datetime.timedelta(days=RANGE_DAYS - 1))
    fresh = sum(brief["new"] and first <= brief["day"] <= now[:10] for brief in briefs)
    return {"read": now, "attention": {"state": "caution" if fresh else "ok", "n": fresh,
                                       "what": f"{'new briefs' if fresh else 'no new brief'} in the last {RANGE_DAYS} days"},
            "reader": {"state": "partial" if bad else "read", "reason": f"{bad} rows were not briefs" if bad else "",
                       "source": SOURCE, "total": None if capped else len(briefs), "shown": len(briefs), "skipped": bad,
                       "capped": capped},
            "briefs": briefs, "topics": found_topics}
