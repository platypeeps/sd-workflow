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
#: and an answer stands only once it rules each of them (`cap_reading`).
CAP_QUESTION = re.compile(r"\ABuild run [0-9a-f]{32}: past the cap of ")
#: The one form of a round-cap answer (operator ruling 2026-12-14, pack sd:13655): one line per blocker,
#: `N: fix|file|reject - reason`, the dash `-`, `\u2013` or `\u2014`, the verb in any case, the reason not
#: empty. Prose is never parsed: two prose parsers in a row read a reason's numbers as blockers.
_CAP_LINE = re.compile(r"[ \t]*([0-9]{1,6})[ \t]*:[ \t]*(fix|file|reject)[ \t]*[-\u2013\u2014][ \t]*(\S.*?)[ \t]*",
                       re.I)
CAP_FORM = "N: fix|file|reject - reason"
#: The round-cap question's two options (`FixSteps.capped_end`), each one verb for every blocker. An answer that
#: is exactly one of them, as a button saved it before the one form, reads so; no text like it does.
CAP_BUTTONS = {"Fix each blocker in the next build": "fix", "Reject each blocker and deliver": "reject"}


def _cap_count(question: str) -> int:
    """How many blockers round-cap `question` names: its numbered lines and the count its overflow line names."""
    numbers = [int(found) for found in re.findall(r"^([0-9]{1,6})\. ", question, re.M)]
    more = re.search(r"^([0-9]{1,6}) more in the ", question, re.M)
    return max(numbers, default=0) + (int(more[1]) if more else 0)


def _cap_label(option: str) -> str:
    """Option text less its ` (Recommended)` mark."""
    return (option or "").strip().removesuffix(" (Recommended)")


def _cap_parse(question: str, ruling: str) -> tuple[dict[int, tuple[str, str]] | None, str]:
    """`ruling` read against round-cap `question`: each blocker's (verb, reason) and "", or None and why the
    answer rules nothing. Blank lines aside, every line is one `_CAP_LINE`, and every blocker has one; or the
    whole answer is the exact text of one button (`CAP_BUTTONS`)."""
    count = _cap_count(question)
    read: dict[int, tuple[str, str]] = {}
    text = RULING.sub("", ruling or "", count=1)
    if count and (verb := CAP_BUTTONS.get(_cap_label(text))):
        return dict.fromkeys(range(1, count + 1), (verb, _cap_label(text))), ""
    for line in text.splitlines():
        if not line.strip():
            continue
        found = _CAP_LINE.fullmatch(line)
        if found is None:
            return None, f"the line {line.strip()[:80]!r} is not `{CAP_FORM}`"
        number = int(found[1])
        if not 1 <= number <= count:
            return None, f"blocker {number} is not one of this question's blockers 1-{count}"
        if number in read:
            return None, f"blocker {number} has two lines"
        read[number] = (found[2].lower(), found[3])
    missing = [number for number in range(1, count + 1) if number not in read]
    if missing or not read:
        return None, f"blocker(s) {', '.join(map(str, missing)) or 'none'} have no line"
    return read, ""


def cap_rulings(question: str, ruling: str) -> dict[int, tuple[str, str]] | None:
    """The (verb, reason) `ruling` gives each blocker of round-cap `question`, or None when it does not parse
    whole (`_cap_parse`): what stands, and what the next run records for each blocker."""
    if not CAP_QUESTION.match(question or ""):
        return None
    return _cap_parse(question, ruling)[0]


def cap_reading(question: str, ruling: str) -> dict[int, str] | None:
    """`cap_rulings`' verbs alone: the ones the next run's rulings file must copy."""
    read = cap_rulings(question, ruling)
    return None if read is None else {number: verb for number, (verb, _reason) in read.items()}


def cap_refusal(question: str, ruling: str) -> str:
    """Why `ruling` rules nothing on round-cap `question`, with an example built from its blockers; "" for an
    answer that stands or another question. The write check (`workflow`) and every wait message read it."""
    if not CAP_QUESTION.match(question or ""):
        return ""
    why = _cap_parse(question, ruling)[1]
    return f"{why}; answer one line per blocker, `{CAP_FORM}`, for example: {cap_example(question)}" if why else ""


def cap_example(question: str, sep: str = " / ") -> str:
    """A whole answer to round-cap `question`, one `fix` line per blocker, joined by `sep`: ` / ` for a message,
    a line break for the Decisions box's placeholder."""
    return sep.join(f"{number}: fix - <reason>" for number in range(1, _cap_count(question) + 1))


def cap_button(question: str, option: str, reason: str = "") -> str:
    """The strict answer one of round-cap `question`'s buttons (`CAP_BUTTONS`) stands for: its verb on every
    blocker, with `reason`, or the option as the reason. "" for any other option or question, and for a `reason`
    that holds a line in the one form: it rules a blocker itself, so the two may disagree."""
    label = _cap_label(option)
    if (not CAP_QUESTION.match(question or "") or label not in CAP_BUTTONS
            or any(_CAP_LINE.fullmatch(line) for line in reason.splitlines())):
        return ""
    reason = " ".join(reason.split()) or label
    return "\n".join(f"{number}: {CAP_BUTTONS[label]} - {reason}" for number in range(1, _cap_count(question) + 1))


def cap_waits(connection: sqlite3.Connection, question: int) -> str:
    """Why round-cap `question` still waits though a ruling answers it: why its newest ruling rules nothing,
    for a refusal to name; "" for another question, no ruling, or one a later note took back."""
    asked = connection.execute("SELECT item, body FROM note WHERE id = ?", (question,)).fetchone()
    if asked is None or not CAP_QUESTION.match(asked["body"] or ""):
        return ""
    ruling = connection.execute("SELECT id, body FROM note WHERE item = ? AND kind = 'decision' AND id > ? AND "
                                "body LIKE ? ORDER BY id DESC LIMIT 1",
                                (asked["item"], question, f"Ruling on note #{question}: %")).fetchone()
    why = cap_refusal(asked["body"], ruling["body"]) if ruling else ""
    if not why or any((undone := UNDONE.match(row["body"] or "")) and int(undone[1] or undone[2]) == ruling["id"]
                      for row in connection.execute("SELECT body FROM note WHERE item = ? AND kind = 'decision' "
                                                    "AND id > ?", (asked["item"], ruling["id"]))):
        return ""
    return f"; its ruling #{ruling['id']} rules nothing: {why}"


def standing_ruling(connection: sqlite3.Connection, question) -> int | None:
    """The newest ruling on `question` that no later reversal or withdrawal took back, or None. A round-cap
    question's ruling that does not parse whole never stands (`cap_reading`), and it still replaces the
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

