"""The Needs you sweep (sd:9759): close what asks for the operator but no longer needs them, each with its reason.

`sd reports sweep` runs it, Today's Clean up runs that line, and the system cron framework runs it nightly. Three
rules close; anything a rule cannot prove stays open:

| asks for the operator            | closes when                                         | stays open when                |
| -------------------------------- | --------------------------------------------------- | ------------------------------ |
| a cron job's attention report    | the host's newest run of the job, after the        | no host stored, no newer run,  |
|                                  | report's, filed nothing (`cron-chain:` row)        | a person's followup is open,   |
|                                  |                                                     | another host's run holds it    |
| a pr- or issue-attention report  | a complete read since it was filed, its state      | never read since, a cut read,  |
|                                  | read, did not see it (`<job>:seen`)                | its state unread, or a         |
|                                  |                                                     | person's followup is open      |
| a question                       | a ruling on it (`Ruling on note #N:`) stands       | no ruling, or a later note     |
|                                  |                                                     | reversed or withdrew it        |

A followup is left alone: `done` resolves what was owed (sd:3505), and a closed item proves nothing about a
followup's own work, such as sending a summary.

A report closes as the report flows close one (`reporting._supersede`, `pr_attention._clear`): the ingest's own
followup is resolved, and a followup anyone else wrote is work still owed, so the report stays. Each close writes
its reason on the item: the status note of a report, a comment beside a resolved note. `apply=False` lists what
would close and writes nothing. Each rule is read again inside the write that closes its row, so an ingest, a run
or a reversal that landed since the first read keeps the row open.

| step                  | state moved                 | failure                 | recovery                          |
| --------------------- | --------------------------- | ----------------------- | --------------------------------- |
| read the open rows    | none                        | the read raises         | nothing closed; the run fails     |
| close one report      | its followup, its status    | the write raises        | its transaction undoes it; named  |
| resolve one note      | the note, one comment       | the write raises        | its transaction undoes it; named  |

Each close is its own transaction, so a failure leaves the rest closed and the next run tries that row again.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, datetime
from typing import TypeGuard

from . import issue_attention, pr_attention, reporting, workflow
from .database import transaction
from .writes import add_note, resolve_note, transition

#: The attention jobs whose alerts clear by a later read (`pr_attention.alert`): job and its seen key.
SEEN = {pr_attention.JOB: pr_attention.SEEN_KEY, issue_attention.JOB: issue_attention.SEEN_KEY}
#: The prefix of every reason this sweep writes.
SWEEP = "needs-you sweep"


def _fields(row) -> dict:
    try:
        fields = json.loads(row["fields"] or "{}")
    except ValueError:
        return {}
    return fields if isinstance(fields, dict) else {}


#: Why a row stays open when the data a clear rests on has the wrong shape (review round 3): proof needs its fields.
BAD_FIELDS = "its report fields are not in the shape a clear needs"
BAD_READ = "the newest read is not in the shape a clear needs"


def _text(value) -> TypeGuard[str]:
    return isinstance(value, str) and value != ""


def _texts(value) -> bool:
    return isinstance(value, list) and all(isinstance(entry, str) for entry in value)


def _time(value) -> datetime | None:
    """An ISO time with its zone, or None: a time a clear compares must be one, never text that merely sorts."""
    if not _text(value):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _body(text) -> dict | None:
    """A heartbeat body as a dict, or None when it does not parse to one: then it proves nothing."""
    try:
        body = json.loads(text)
    except (TypeError, ValueError, RecursionError):
        return None
    return body if isinstance(body, dict) else None


def _report_cleared(connection: sqlite3.Connection, row, fields: dict) -> tuple[str | None, str]:
    """Why `row`'s condition cleared, or None and why that is not known.

    Every stored value a clear rests on is checked for its shape first: a field or a heartbeat of another shape
    keeps the row open, never closes it and never stops the sweep.
    """
    report = found if isinstance(found := fields.get("report"), dict) else {}
    # A reopen outranks the evidence before it (review round 6): only a run or a read after it can clear the row.
    reopened = _reopened(connection, row["id"])
    job, host, basis = report.get("job"), report.get("host"), report.get("attention_basis")
    if job is not None and not _text(job):
        return None, BAD_FIELDS
    if job in SEEN:
        if not _text(basis):
            return None, BAD_FIELDS
        seen = connection.execute("SELECT body, timestamp FROM state WHERE kind = 'heartbeat' AND key = ?"
                                  " ORDER BY id DESC LIMIT 1", (SEEN[job],)).fetchone()
        # By the second: the read that filed the alert records it seen in that second, so only a later read counts.
        if seen is None or (seen["timestamp"] or "")[:19] <= (row["created_at"] or "")[:19]:
            return None, "no read since it was filed"
        if reopened and seen["timestamp"][:19] <= reopened.isoformat()[:19]:
            return None, REOPENED
        read = _body(seen["body"])
        # `pr_attention.alert` writes all three: a list of seen states, `complete`, and a list of unread kinds.
        if read is None or not _texts(read.get("seen")) or not _texts(read.get("unread")) \
                or not isinstance(read.get("complete"), bool):
            return None, BAD_READ
        # Absence proves a clear only from a complete read that read this state (`pr_attention.alert`).
        if read["complete"] is not True or basis.split(" ", 1)[0] in read["unread"]:
            return None, "the newest read did not read its state"
        if basis in read["seen"]:
            return None, "its state still holds"
        return f"the read at {seen['timestamp']} no longer sees {basis}", ""
    if not job or not host:
        return None, "no job or host stored" if host is None or _text(host) else BAD_FIELDS
    if not _text(host):
        return None, BAD_FIELDS
    repeats = found if isinstance(found := fields.get("repeats"), dict) else {}
    # The report's end, which a clean run must come after: two real times, compared as times (review round 4).
    ended = _time(repeats.get("last_ended") or report.get("ended"))
    if ended is None:
        return None, BAD_FIELDS
    # As `reporting._host_reports`: a report another host's newest run folded into is that host's finding.
    prefix = f"{reporting.CHAIN_KEY}{job}@"
    if connection.execute("SELECT 1 FROM state WHERE kind = 'heartbeat' AND substr(key, 1, ?) = ? AND key != ?"
                          " AND CASE WHEN json_valid(body) THEN json_extract(body, '$.item') END = ?",
                          (len(prefix), prefix, prefix + host, row["id"])).fetchone():
        return None, f"another host's newest run of {job} holds it"
    chain = connection.execute("SELECT body FROM state WHERE kind = 'heartbeat' AND key = ? ORDER BY id DESC LIMIT 1",
                               (f"{reporting.CHAIN_KEY}{job}@{host}",)).fetchone()
    # `reporting`'s chain row is `{"run_id", "ended", "item"}`; a clean run is one whose `item` is stored as null.
    last = (_body(chain["body"]) if chain else None) or {}
    run = last.get("run_id")
    run_ended = _time(last.get("ended"))
    if not _text(run) or run_ended is None or "item" not in last or last["item"] is not None or not run_ended > ended:
        return None, f"no clean run of {job} on {host} since"
    if reopened and not run_ended > reopened:
        return None, REOPENED
    if connection.execute("SELECT 1 FROM item WHERE source = 'cron-report' AND external_id = ?",
                          (f"{job}:{run}",)).fetchone() or reporting._folded_into(connection, job, run):
        return None, f"{job}'s newest run on {host} filed a report"
    return f"{reporting.RECOVERED}{job}:{run} on {host} ended {last['ended']}", ""


REOPENED = "no evidence since the operator reopened it"


def _reopened(connection: sqlite3.Connection, item: int) -> datetime | None:
    """When `item` last left done, or None if it never did; a stamp that is no time is the end of time: no clear."""
    note = connection.execute("SELECT timestamp FROM note WHERE item = ? AND kind = 'status_change'"
                              " AND body LIKE 'done -> %' ORDER BY id DESC LIMIT 1", (item,)).fetchone()
    if note is None:
        return None
    return _time(note["timestamp"]) or datetime.max.replace(tzinfo=UTC)


def _report_check(connection: sqlite3.Connection, item: int) -> tuple[str | None, str]:
    """Why report `item` may close, or None and why not; the ingest's own followup alone may be open."""
    row = connection.execute(f"SELECT * FROM item WHERE id = ? AND {reporting.OPEN_REPORT}", (item,)).fetchone()
    if row is None:
        return None, "no longer open"
    why, unsure = _report_cleared(connection, row, _fields(row))
    if why is not None and _foreign_followups(connection, row):
        return None, "a followup someone else wrote is open"
    return why, unsure


def _foreign_followups(connection: sqlite3.Connection, row) -> bool:
    ingests = reporting._ingest_followup_for(row["fields"])
    return any(note["session"] != reporting.INGEST_SESSION or note["body"] != ingests
               for note in connection.execute("SELECT session, body FROM note WHERE item = ? AND kind = 'action'"
                                              " AND resolved_at IS NULL", (row["id"],)))


def _close_report(connection: sqlite3.Connection, item: int, why: str, who: str) -> None:
    """Close one report as the report flows do: resolve the ingest's own followup, then move it to done."""
    own = [note["id"] for note in connection.execute("SELECT id FROM note WHERE item = ? AND kind = 'action'"
                                                     " AND resolved_at IS NULL", (item,))]
    for note in own:
        resolve_note(connection, note)
    transition(connection, item, "done", who=who, reason=f"{why}; {SWEEP}"
               + (f"; resolved the ingest's action {', '.join(map(str, own))}" if own else ""))


def _question_check(connection: sqlite3.Connection, note: int) -> tuple[str | None, str]:
    row = connection.execute("SELECT * FROM note WHERE id = ? AND resolved_at IS NULL", (note,)).fetchone()
    ruling = standing_ruling(connection, row) if row else None
    return (f"answered by decision #{ruling}", "") if ruling else (None, "no standing ruling")


def _close_question(connection: sqlite3.Connection, note, why: str, who: str) -> None:
    resolve_note(connection, note["id"])
    add_note(connection, note["item"], "comment", f"{SWEEP}: resolved {note['kind']} #{note['id']}: {why}",
             session=who)


def sweep(connection: sqlite3.Connection, *, who: str, apply: bool = True) -> dict:
    """Close each attention row no longer relevant; `closed` and `kept` rows name the item, the row and why.

    `problems` names a close that raised; the rest still ran.
    """
    closed, kept, problems = [], [], []

    def settle(entry: dict, check, close) -> None:
        why, unsure = check()
        if why is None:
            kept.append({**entry, "why": unsure})
            return
        try:
            if apply:
                with transaction(connection):
                    why, unsure = check()  # again inside the write: an ingest, a run or a reversal may have landed
                    if why is None:
                        kept.append({**entry, "why": unsure})
                        return
                    close(why)
            closed.append({**entry, "why": why})
        except (workflow.WorkflowError, sqlite3.Error) as error:
            problems.append({**entry, "why": f"{why}: {error}"})

    for row in connection.execute("SELECT * FROM item WHERE kind = 'report' AND source = 'cron-report'"
                                  f" AND {reporting.OPEN_REPORT} ORDER BY id").fetchall():
        fields = _fields(row)
        if fields.get("attention") is not True or "record" in fields:
            continue
        settle({"item": row["id"], "kind": "report", "title": row["title"]},
               lambda item=row["id"]: _report_check(connection, item),
               lambda why, item=row["id"]: _close_report(connection, item, why, who))

    for note in connection.execute("SELECT * FROM note WHERE kind = 'question' AND resolved_at IS NULL"
                                   " ORDER BY id").fetchall():
        if standing_ruling(connection, note) is None:
            continue  # an unanswered question is the Decisions list's, not this sweep's to doubt
        settle({"item": note["item"], "kind": "question", "note": note["id"], "title": _first(note["body"])},
               lambda note=note: _question_check(connection, note["id"]),
               lambda why, note=note: _close_question(connection, note, why, who))
    return {"applied": apply, "closed": closed, "kept": kept, "problems": problems}


#: A ruling, as Decisions writes it (`decisions.RULING`, `review.RULING`), and the two notes that take one back:
#: Decisions' reversal and a review batch's withdrawal. Each reopens the question it ruled.
RULING = re.compile(r"\ARuling on note #([0-9]+): ")
#: A withdrawal names its ruling's own note, alone or before `review.WITHDRAWN`'s `; sd:N stays filed`.
UNDONE = re.compile(r"\A(?:Reversed ruling #([0-9]+)\b|Withdrawn: ruling #([0-9]+) on note #([0-9]+)(?:;|\Z))")


#: A build run's round-cap question (`FixSteps.capped_end`, pack sd:13825): its numbered lines are the blockers,
#: and an answer stands only once it rules each of them (`cap_unruled`).
CAP_QUESTION = re.compile(r"\ABuild run [0-9a-f]{32}: past the cap of ")
#: One whole blocker number: no digit, letter or decimal part runs on from it, so `2x` or `1.5` rules nothing.
_CAP_NUMBER = r"[0-9]+(?![0-9A-Za-z_]|\.[0-9])"
#: An action word and what it rules: every blocker (group 2) or a list of numbers (group 3).
_CAP_ACTION = r"(fix|file|reject)\s+(?:(each|every|all)\b|(?:blockers?\s+)?"
#: One directive: `FIX 1, 2, and 3`, `reject each`, `FILE blocker 4`; it counts only where `_CAP_START` allows.
_CAP_DIRECTIVE = re.compile(
    r"\b" + _CAP_ACTION + rf"({_CAP_NUMBER}(?:\s*(?:,\s*(?:and\s+)?|and\s+|&\s*|\+\s*){_CAP_NUMBER})*))", re.I)
#: What may stand before a directive, spaces aside: the answer's start, a punctuation mark, a bullet or `and`.
#: An action word after any other word (`the fix 3 lines up`, `as fix 1 would`) is part of a reason.
#: Matched against the text before the directive as it stands, its line break kept (advisory at 77b395f56).
_CAP_START = re.compile(r"(?:\A|[;.,:!?()\n*\-]|\band)[ \t]*\Z", re.I)
#: What may follow a counted blocker number, spaces aside: a mark, a line end, the text's end, a dash before a
#: reason, or the next directive. A number before a word (`2 tests`, `3 times`, `1 more`) is prose, and so is
#: one `and`, `&` or `+` joins only to such a number (lead review at 77b395f56).
_CAP_END = re.compile(r"[ \t]*(?:\Z|[,;.:()\n]|[-\u2013\u2014](?=\s)|(?:and[ \t]+)?(?:fix|file|reject)\b)", re.I)
#: An action word and numbers anywhere, a reason's words and partial numbers (`2x`) too: a superset of what
#: `_CAP_DIRECTIVE` and the parser before pack sd:13858 read, so a ruling they would read another way holds.
_CAP_MENTION = re.compile(r"\b" + _CAP_ACTION + r"([0-9]+(?:\s*(?:,(?:\s*and)?|and|&|\+)\s*[0-9]+)*))", re.I)


def _number(text: str, count: int) -> int | None:
    """Blocker number `text` of 1..`count`, or None: a number past six digits names no blocker, and `int()`
    refuses one past 4300 digits, so it is never converted."""
    digits = text.lstrip("0")
    return int(digits) if digits and len(digits) <= 6 and int(digits) <= count else None


def _cap_count(question: str) -> int:
    """How many blockers round-cap `question` names: its numbered lines and the count its overflow line names."""
    numbers = [_number(found, 999999) or 0 for found in re.findall(r"^([0-9]+)\. ", question, re.M)]
    more = re.search(r"^([0-9]+) more in the ", question, re.M)
    return max(numbers, default=0) + ((_number(more[1], 999999) or 0) if more else 0)


def _ruled(found: re.Match, count: int, ruled: dict[int, set[str]], listed: list[str] | None = None) -> None:
    """Add what directive `found` rules, of blockers 1..`count`, to `ruled`: every number it lists, or those
    of `listed`."""
    word, each = found[1].lower(), found[2]
    numbers = re.findall(r"[0-9]+", found[3]) if listed is None and not each else listed or []
    for number in range(1, count + 1) if each else (_number(text, count) for text in numbers):
        if number is not None:
            ruled.setdefault(number, set()).add(word)


def _counted(text: str, found: re.Match) -> list[str]:
    """The numbers directive `found` in `text` counts (`_CAP_END`): the last where a mark, the end or the next
    directive follows it; an earlier one where a comma ends it, or where it joins a counted number. In
    `REJECT 1, and 2 tests cover it` only 1 counts."""
    if found[2]:
        return []
    numbers = list(re.finditer(r"[0-9]+", found[3]))
    counted: list[str] = []
    joined = _CAP_END.match(text, found.end(3)) is not None
    for index in range(len(numbers) - 1, -1, -1):
        if index < len(numbers) - 1:
            joined = found[3][numbers[index].end():numbers[index + 1].start()].lstrip().startswith(",") or joined
        if joined:
            counted.append(numbers[index][0])
    return counted


def cap_rulings(question: str, ruling: str) -> dict[int, set[str]]:
    """Each blocker number of round-cap `question` with the rulings `ruling` gives it: `fix`, `file`, `reject`;
    {} for any other question. The blockers are its numbered lines and the count its overflow line names. A
    directive starts the answer, a clause or a sentence, or follows a mark, `and` or another directive:
    `FIX 1: why. REJECT 2 (why) and FILE 3` rules all three, and `FIX 1; REJECT 2, the fix 3 lines up is
    wrong` rules 3 nothing. A number before a word is prose (`_counted`). `fix each blocker` rules all of
    them, as the question's options say."""
    if not CAP_QUESTION.match(question or ""):
        return {}
    count = _cap_count(question)
    text = RULING.sub("", ruling or "", count=1)
    ruled: dict[int, set[str]] = {}
    last = 0
    for found in _CAP_DIRECTIVE.finditer(text):
        # A bounded look back: a run of spaces past it reads as a break, as a line apart does.
        before = text[max(last, found.start() - 64):found.start()]
        if not before.strip() and len(before) == 64 or _CAP_START.search(before):
            _ruled(found, count, ruled, _counted(text, found))
            last = found.end()
    return ruled


def _cap_mentions(question: str, ruling: str) -> dict[int, set[str]]:
    """`cap_rulings` read from every action word in `ruling`, wherever it stands (`_CAP_MENTION`)."""
    count = _cap_count(question)
    ruled: dict[int, set[str]] = {}
    for found in _CAP_MENTION.finditer(RULING.sub("", ruling or "", count=1)):
        _ruled(found, count, ruled)
    return ruled


def cap_unruled(question: str, ruling: str) -> list[int]:
    """The blocker numbers of round-cap `question` that `ruling` does not rule exactly one way (lead ruling,
    round 2 of pack sd:13825); [] for any other question. The one check, at the write and every read after:
    a blocker the directives (`cap_rulings`) leave unruled or rule two ways is unruled, and so is one that any
    action word in the answer, a reason's too, rules another way (`_cap_mentions`): `REJECT 2. FIX 2` or
    `FIX 1, and 2, though I would reject 2`. No order says which the lead meant, so the question waits for
    the lead to rule it again (lane review of build/sd-3759, pack sd:13655)."""
    if not CAP_QUESTION.match(question or ""):
        return []
    count = _cap_count(question)
    ruled, mentioned = cap_rulings(question, ruling), _cap_mentions(question, ruling)
    return [number for number in range(1, count + 1)
            if len(ruled.get(number, ())) != 1 or mentioned.get(number, set()) != ruled[number]]


def cap_reading(question: str, ruling: str) -> dict[int, str] | None:
    """The one ruling `ruling` gives each blocker of round-cap `question`, or None when `cap_unruled` names
    any: what stands, and what the next run's rulings file must copy."""
    if not CAP_QUESTION.match(question or "") or cap_unruled(question, ruling):
        return None
    return {number: next(iter(words)) for number, words in cap_rulings(question, ruling).items()}


def cap_waits(connection: sqlite3.Connection, question: int) -> str:
    """Why round-cap `question` still waits though a ruling answers it: the blockers its newest ruling leaves
    unruled, for a refusal to name; "" for another question or none."""
    asked = connection.execute("SELECT item, body FROM note WHERE id = ?", (question,)).fetchone()
    if asked is None or not CAP_QUESTION.match(asked["body"] or ""):
        return ""
    ruling = connection.execute("SELECT id, body FROM note WHERE item = ? AND kind = 'decision' AND id > ? AND "
                                "body LIKE ? ORDER BY id DESC LIMIT 1",
                                (asked["item"], question, f"Ruling on note #{question}: %")).fetchone()
    missing = cap_unruled(asked["body"], ruling["body"]) if ruling else []
    return (f"; its ruling #{ruling['id']} leaves blocker(s) {', '.join(map(str, missing))} unruled: rule every "
            f"blocker FIX, FILE or REJECT" if missing else "")


def standing_ruling(connection: sqlite3.Connection, question) -> int | None:
    """The newest ruling on `question` that no later reversal or withdrawal took back, or None. A round-cap
    question's ruling that leaves a blocker unruled never stands (`cap_reading`), and it still replaces the
    ruling before it: the question waits, never on an older answer the lead replaced (pack sd:13655)."""
    keys = question.keys()
    asked = question["body"] if "body" in keys else (connection.execute(
        "SELECT body FROM note WHERE id = ?", (question["id"],)).fetchone() or {"body": ""})["body"]
    capped = bool(CAP_QUESTION.match(asked or ""))
    standing = None
    for decision in connection.execute("SELECT id, body FROM note WHERE item = ? AND kind = 'decision' AND id > ?"
                                       " ORDER BY id", (question["item"], question["id"])).fetchall():
        body = decision["body"] or ""
        if (ruled := RULING.match(body)) and int(ruled[1]) == question["id"]:
            standing = None if capped and cap_reading(asked, body) is None else decision["id"]
        elif ((undone := UNDONE.match(body)) and standing is not None and int(undone[1] or undone[2]) == standing
              and (undone[3] is None or int(undone[3]) == question["id"])):
            standing = None
    return standing


def _first(text) -> str:
    return str(text or "").strip().partition("\n")[0][:120]

