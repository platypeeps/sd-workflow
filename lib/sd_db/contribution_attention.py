"""The reasons a contribution row shows, with a hint on a comment the operator replied after (sd:13741).

The hint is never an answer: the comment stays on the operator until they acknowledge it. Which comment a reply
answers is not guessed, since every rule that did closed another person's question.
"""

from __future__ import annotations

from .shadow_sync import parse_iso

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
