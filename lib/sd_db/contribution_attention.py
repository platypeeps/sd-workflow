"""The reasons a contribution row shows, with a hint on a comment the operator replied after (sd:13741).

The hint is never an answer: the comment stays on the operator until they acknowledge it. Which comment a reply
answers is not guessed, since every rule that did closed another person's question. A pull's merge gate says
whether it waits on a required check, not reviewers (sd:15449).
"""

from __future__ import annotations

from datetime import datetime

from .shadow_sync import parse_iso
from .writes import stamp

REPLIED = " · you replied after this"


def reasons(source: dict) -> list[str]:
    """Each listed event's reason, with `REPLIED` on a comment the operator commented after. A reply counts from
    when it was posted, since an edit of an older one answers nothing; a comment, from its last edit. An
    observation stored before `posted` was read gives no hint until the next sync."""
    observation = source["observation"] or {}
    operator = str((observation.get("operator") or {}).get("id"))
    comments = [(at, event) for event in observation.get("events") or []
                if event["kind"] == "comment" and (at := parse_iso(event["at"]))]
    newest = max((at for _, event in comments if str(event["actor_id"]) == operator
                  and (at := parse_iso(event.get("posted")))), default=None)
    replied = {"event:" + str(event["id"]) for at, event in comments if newest and at < newest}
    return [event["reason"] + (REPLIED if event["id"] in replied else "") for event in source["attention"]]


def merged(active: list[dict]) -> list[str]:
    """The distinct reasons of a row's sources, replied ones first: the page draws the last, so a replied comment
    never covers a request with no reply."""
    found = dict.fromkeys(reason for source in active for reason in source["reasons"])
    return sorted(found, key=lambda reason: not reason.endswith(REPLIED))


def valid_gate(gate) -> bool:
    """Whether a read `merge_gate` is None or the shape `contribution_github._gate` gives, checked before use."""
    return gate is None or (isinstance(gate, dict) and set(gate) == {"review_required", "checks"}
                            and type(gate["review_required"]) is bool and isinstance(gate["checks"], list)
                            and all(isinstance(name, str) and name for name in gate["checks"]))


def gate_checks(observation: dict) -> list[str]:
    """The required checks a pull waits on in place of reviewers (sd:15449): its branch needs no approval it lacks
    and its head has not finished each one, as a gate status that never posted. [] when unknown or none."""
    gate = observation.get("merge_gate") or {}
    return [] if gate.get("review_required") is not False else list(gate.get("checks") or [])


def gate_kept(before: dict | None, value: dict) -> dict:
    """`value`, a checked pull reading about to replace `before`, its gate saying `since` when it needs no review,
    and `waits`, each wait on `gate_checks` as `[start, end]`, `end` None while it lasts (sd:15499): neither an
    approval nor a check changes a lane, so no lane note holds when one ended a wait.

    A reading that still needs none keeps the `since` it had, checks left or not, so a later approval moves
    nothing. The first one after a reading that needed a review takes its newest approval, else its own time.
    A check wait starts at that `since`, once, else at the reading that first finds the check pending. One the first
    gate read finds has start None, as no reading saw the pull wait on reviewers: it starts with the lane that
    reading, `read`, fell in, which `gate_waits` finds, as lane notes may be backfilled after it. It ends at the reading that finds no check left, or a review needed again. A failed gate read
    says nothing, so it carries the last gate read as `last_gate` (sd:15512)."""
    held = _gate_held(before)
    gate = value.get("merge_gate")
    if gate is None:
        if held:
            value["last_gate"] = held
        return value
    at = stamp(value["observed_at"])
    waits, read = _gate_kept(before)
    since = held.get("since") if gate["review_required"] is False else None
    if gate["review_required"] is False and held.get("review_required") is True:
        approved = [stamp(review["at"]) for review in value["reviews"] if review["state"] == "APPROVED"]
        since = max(approved, default=at)
    pending = bool(waits) and waits[-1][1] is None
    if gate_checks(value) and not pending:
        # Never before the last wait's end, which an older approval can precede: that time would count twice.
        waits.append([max([since or at, *(end for _, end in waits)]) if held else None, None])
    elif pending and not gate_checks(value):
        waits[-1][1], since = at, None
    value["merge_gate"] = {**gate, "since": since, "waits": waits, "read": read or at}
    return value


def _gate_held(observation: dict | None) -> dict:
    """The last merge gate a reading of the pull gave, its own or the one it carries; {} for none."""
    return (observation or {}).get("merge_gate") or (observation or {}).get("last_gate") or {}


def _gate_kept(observation: dict | None) -> tuple[list, str | None]:
    """The `waits` and `read` a reading's gate holds, copied (`gate_kept`), each checked before use: a stored gate
    that fails here fails `pr_waits` for every pull and each later read of its own.

    A gate stored before they were kept, or whose `waits` do not read, has one wait while a check is left, from its
    `since`. One with no `read` that reads, as this change first wrote, has its own reading's time."""
    held = _gate_held(observation)
    read = next((at for at in (held.get("read"), (observation or {}).get("observed_at")) if held and parse_iso(at)), None)
    waits = held.get("waits")
    if not isinstance(waits, list) or not all(isinstance(wait, list) and len(wait) == 2 and all(
            at is None or parse_iso(at) for at in wait) for wait in waits):
        waits = [[held.get("since") if parse_iso(held.get("since")) else None, None]] \
            if gate_checks({"merge_gate": held}) else []
    return [list(wait) for wait in waits], read


def gate_waits(observation: dict | None, notes: list[dict]) -> list:
    """Each wait on `gate_checks` a reading keeps, one with no start from the start of the lane its first gate reading
    fell in: the last of the pull's lane `notes` (one or more) at or before it, else that reading.

    An open pull whose gate read failed gives no wait still open, as `gate_checks` names none: its time reads as the
    reviewers' until a gate read finds the wait again (sd:15641). A closed or merged pull is read with no gate."""
    waits, read = _gate_kept(observation)
    if observation and observation.get("state") == "open" and not observation.get("merge_gate"):
        waits = [wait for wait in waits if wait[1] is not None]
    instant = datetime.fromisoformat
    began = next((note["at"] for note in reversed(notes) if read is None or instant(note["at"]) <= instant(read)), read)
    return [[start or began, end] for start, end in waits]


def on_checks(waits: list, start: str, end: str) -> int:
    """The seconds from `start` to `end` that `waits` (`gate_waits`) cover; one with no end is open there."""
    instant = datetime.fromisoformat
    first, last = instant(start), instant(end)
    return sum(max(0, int((min(last, instant(ended or end)) - max(first, instant(began))).total_seconds()))
               for began, ended in waits)


def reviewed_by(observation: dict, operator: str) -> bool:
    """Whether `operator` has reviewed the pull: that answers an @mention, which GitHub keeps for the pull's life."""
    return bool(operator) and any(str(review.get("actor_id")) == operator for review in observation.get("reviews") or [])
