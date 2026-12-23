"""The reasons a contribution row shows, with a hint on a comment the operator replied after (sd:13741).

The hint is never an answer: the comment stays on the operator until they acknowledge it. Which comment a reply
answers is not guessed, since every rule that did closed another person's question. A pull's merge gate says
whether it waits on a required check, not reviewers (sd:15449).
"""

from __future__ import annotations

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
    """`value`, a checked pull reading about to replace `before`, its gate saying `since` when it needs no review:
    an approval changes no lane, so no lane note holds when the reviewers' wait ended.

    A reading that still needs none keeps the `since` it had, checks left or not, so a later approval or a check
    run again moves nothing. The first one after a reading that needed a review takes its newest approval, else its
    own time. Any other has None: no reading saw the pull wait on reviewers, so an approval nobody asked for ends no
    wait. A failed gate read says nothing, so it carries the last gate read as `last_gate` (sd:15512)."""
    held = (before or {}).get("merge_gate") or (before or {}).get("last_gate") or {}
    gate = value.get("merge_gate")
    if gate is None and held:
        value["last_gate"] = held
    elif gate and gate["review_required"] is False:
        since = held.get("since")
        if held.get("review_required") is True:
            approved = [stamp(review["at"]) for review in value["reviews"] if review["state"] == "APPROVED"]
            since = max(approved, default=stamp(value["observed_at"]))
        value["merge_gate"] = {**value["merge_gate"], "since": since}
    return value


def gate_since(observation: dict, began: str) -> str:
    """When a pull that waits on `gate_checks` stopped waiting on reviewers: `gate_kept`'s `since`, or `began`,
    its lane's start, when that is later or no reading saw it wait on them."""
    return max(began, (observation.get("merge_gate") or {}).get("since") or began)
