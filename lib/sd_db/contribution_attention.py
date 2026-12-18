"""Which contribution events wait on the operator: the attention rules of a pull request and of an issue.

Split from `contributions` at its file ceiling; `contributions` calls these and imports the helpers back.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime

from .workflow import WorkflowError


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


def _moment(value) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError()
        return parsed
    except (AttributeError, TypeError, ValueError):
        raise WorkflowError("observation time must be an ISO timestamp with timezone") from None


def _event(identifier, reason, *, kind="activity", url=None) -> dict:
    return {"id": str(identifier), "reason": reason, "kind": kind, "url": url}


def pull_attention(observation: dict, previous: dict, contexts: dict[str, str]) -> tuple[list[dict], str | None]:
    attention = []
    operator = str(observation["operator"]["id"])
    current_state = observation["state"]
    context = [_event(identifier, why.replace("-", " ").capitalize()) for why, identifier in contexts.items()]
    if str(observation["author"]["id"]) != operator:
        return context, previous.get("ci_baseline")
    # The author asking for review again answers what came before (sd:8116): a reviewer's changes request
    # before the author asked that reviewer again, and any comment before the author's newest request.
    asked = [(_moment(event["at"]), str(event.get("reviewer_id"))) for event in observation["events"]
             if event["kind"] == "review_requested" and str(event["actor_id"]) == operator]
    requested = [at for at, _ in asked]
    # The operator's later comment answers (sd:13741): an inline reply the comments before it in its review `thread`;
    # a top-level comment or a review's text only the newest conversation ask before it, so independent questions
    # stay on you. A push answers nothing, nor does the review GitHub wraps each inline reply in. A comment counts
    # from when it was made: its `at` moves with each edit, so an old comment edited later answers nothing newer.
    replies: dict[str, list] = {}
    answered = set()
    asks = [(_moment(e.get("created_at") or e["at"]), i, e) for i, e in enumerate(observation["events"])
            if e["kind"] == "comment" and e.get("thread") is None and str(e["actor_id"]) != operator
            and (e.get("maintainer") is True or e.get("mentions_operator") is True)]
    for event in observation["events"]:
        if event["kind"] == "comment" and str(event["actor_id"]) == operator and event.get("created_at"):
            at = _moment(event["created_at"])
            if event.get("thread") is not None:
                replies.setdefault(event["thread"], []).append(at)
            elif before := [ask for ask in asks if ask[0] < at]:
                newest = max(before, key=lambda ask: ask[:2])[2]
                if _moment(newest["at"]) < at:
                    answered.add(newest["id"])
    latest = {}
    for position, review in enumerate(observation["reviews"]):
        actor = str(review["actor_id"])
        if actor == operator or review["state"] not in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
            continue
        if any(at > _moment(review["at"]) and reviewer == actor for at, reviewer in asked):
            continue
        order = (_moment(review["at"]), position)
        if actor not in latest or order > latest[actor][0]:
            latest[actor] = (order, review)
    if current_state == "open":
        for _, review in latest.values():
            if review["state"] == "CHANGES_REQUESTED":
                attention.append(_event("review:" + str(review["id"]), "Changes requested"))
    lifecycle = {}
    for position, event in enumerate(observation["events"]):
        kind = event["kind"]
        family = "label:" + str(event.get("label")) if kind in {"label_added", "label_removed"} else \
            "draft" if kind in {"converted_to_draft", "ready_for_review"} else \
            "closed" if kind in {"closed", "reopened"} else None
        if family:
            order = (_moment(event["at"]), position)
            if family not in lifecycle or order > lifecycle[family][0]:
                lifecycle[family] = (order, event)
    events = [event for event in observation["events"] if event["kind"] == "comment"]
    events.extend(value[1] for value in lifecycle.values())
    for event in events:
        if str(event["actor_id"]) == operator:
            continue
        kind = event["kind"]
        if kind == "comment" and (event["id"] in answered or any(
                _moment(event["at"]) < at for at in requested + replies.get(event.get("thread"), []))):
            continue
        reason = None
        if kind == "comment" and (event.get("maintainer") is True or event.get("mentions_operator") is True):
            reason = "Maintainer comment" if event.get("maintainer") else "Mentioned you"
        elif kind == "label_added" and event.get("label") in observation.get("blocking_labels", []) \
                and event.get("label") in observation.get("labels", []):
            reason = "Blocking label: " + event["label"]
        elif kind == "converted_to_draft" and observation["draft"] is True:
            reason = "Maintainer converted pull request to draft"
        elif kind == "closed" and current_state == "closed":
            reason = "Closed without merge"
        if reason and current_state != "merged":
            attention.append(_event("event:" + str(event["id"]), reason, url=event.get("url")))
    baseline = previous.get("ci_baseline")
    if current_state == "open":
        ci = observation["ci"]
        prior_ci = [v for v in previous["attention"] if v["kind"] == "ci"]
        if ci == "failure" and baseline == "success":
            identity = _digest({"head": observation["head"], "checks": sorted(observation["ci_ids"])})
            attention.append(_event("ci:" + identity, "CI changed from passing to failing", kind="ci"))
        elif ci in {"failure", "pending", "unknown"}:
            attention.extend(prior_ci)
        if observation["mergeable"] == "conflicting":
            if previous.get("mergeability_baseline") == "conflicting":
                attention.extend(v for v in previous["attention"] if v["kind"] == "conflict")
            else:
                identity = _digest({"head": observation["head"], "base": observation["base"]})
                attention.append(_event("conflict:" + identity, "Pull request has merge conflicts", kind="conflict"))
        elif observation["mergeable"] == "unknown":
            attention.extend(v for v in previous["attention"] if v["kind"] == "conflict")
        attention.extend(context)
        if ci in {"success", "failure"}:
            baseline = ci
    return attention, baseline


def issue_attention(observation: dict, previous: dict) -> list[dict]:
    """Issue events that need the operator; wider than the pull rule on comments.

    A watched issue has no review machinery to carry a maintainer's answer,
    so any comment by someone else is the signal. The label rule is the pull
    rule unchanged, and the close reason is the operator-facing string:
    "Closed without merge" is pull-request vocabulary and never appears here.
    """
    attention = []
    operator = str(observation["operator"]["id"])
    current_state = observation["state"]
    lifecycle = {}
    for position, event in enumerate(observation["events"]):
        kind = event["kind"]
        family = "label:" + str(event.get("label")) if kind in {"label_added", "label_removed"} else \
            "closed" if kind in {"closed", "closed_completed", "closed_not_planned", "reopened"} else None
        if family:
            order = (_moment(event["at"]), position)
            if family not in lifecycle or order > lifecycle[family][0]:
                lifecycle[family] = (order, event)
    events = [event for event in observation["events"] if event["kind"] == "comment"]
    events.extend(value[1] for value in lifecycle.values())
    for event in events:
        if str(event["actor_id"]) == operator:
            continue
        kind = event["kind"]
        reason = None
        if kind == "comment":
            reason = "Maintainer comment" if event.get("maintainer") is True \
                else "Mentioned you" if event.get("mentions_operator") is True else "New comment"
        elif kind == "label_added" and event.get("label") in observation.get("blocking_labels", []) \
                and event.get("label") in observation.get("labels", []):
            reason = "Blocking label: " + event["label"]
        elif kind == "closed_completed" and current_state == "closed":
            reason = "Closed as completed"
        elif kind == "closed_not_planned" and current_state == "closed":
            reason = "Closed as not planned"
        elif kind == "closed" and current_state == "closed":
            reason = "Closed"
        elif kind == "reopened" and current_state == "open":
            reason = "Reopened"
        if reason:
            attention.append(_event("event:" + str(event["id"]), reason, url=event.get("url")))
    return attention
