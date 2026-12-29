"""Additive workflow state; legacy result fields and exit codes stay authoritative."""

from __future__ import annotations

import re
import subprocess


def blocked(code: str, boundary: str, next_action: str, *, state: str = "policy_block",
            approval_required: bool = False) -> dict:
    return {"state": state, "blocker": {"code": code, "boundary": boundary,
            "retryable": state == "retryable_failure", "approval_required": approval_required},
            "next_action": next_action}


#: A connection that failed under a call, as gh (Go's words) or git says it (sd:15344).
NETWORK_FAULT = (r"REFUSED_STREAM|stream error|connection reset|connection refused|error connecting to|no such host|"
                 r"could not resolve host|network is unreachable|unexpected EOF|: EOF\b|TLS handshake timeout|i/o timeout")
#: A GitHub fault a rerun may pass: a 5xx as gh (`HTTP 502`) or git (`error: 502`) words it, a failed connection,
#: a timeout or a rate limit. A bare number is not one: a pull request is numbered #502 too (sd:12215). Nor is any
#: other 4xx, whatever its text names: it is GitHub's answer (sd:15344).
TRANSIENT_GITHUB = re.compile(r"rate limit|\A(?!.*HTTP 4\d\d).*(?:HTTP 5\d\d|error: 5\d\d|timed out|timeout|"
                              rf"{NETWORK_FAULT})", re.IGNORECASE | re.DOTALL)
#: A fault the same call may pass seconds later (sd:15344): a 5xx or a failed connection, and no 4xx, so not a rate limit.
PASSING_FAULT = re.compile(rf"(?!.*HTTP 4\d\d).*(?:HTTP 5\d\d|{NETWORK_FAULT})", re.IGNORECASE | re.DOTALL)
#: The blocker codes a failed GitHub call answers with, its text passed through. A gate that timed out
#: (`gate_failed`) or a moved base is not among them, whatever its text says.
TRANSIENT_CODES = ("command_failed", "command_unavailable", "review_threads_unread")


def transient_github(answer: dict) -> bool:
    """Whether `sd-ship merge` answered with a GitHub fault the lane may retry in place (sd:12215).

    One test for both ends: `sd-ship`'s tests ask it of the refusals a failed
    call raises, and the lane asks it of the answer. Retryable, one of
    `TRANSIENT_CODES`, and a text naming the fault; any other refusal fails as before.
    """
    blocker = (answer.get("workflow") or {}).get("blocker") or {}
    return (not answer.get("ok") and blocker.get("retryable") is True and blocker.get("code") in TRANSIENT_CODES
            and bool(TRANSIENT_GITHUB.search(str(answer.get("error") or ""))))


#: `sd_db` faults of the hub's transport or build, by class name (sd:3239): a dropped session, a write
#: the hub says did not commit, and the refusals a hub upgrade leaves until the satellite's self-install
#: or the hub's restart. `UnknownOutcome` is not one: its write may have committed, so nothing reruns it.
#: `SchemaTooOld` is the database a pack landing left behind its library until `sd db migrate` runs; the
#: entry is untouched, and the lane stops rather than fail every pending entry in turn (sd:3475).
HUB_FAULTS = frozenset({"HubUnreachable", "TransactionLost", "BuildMismatch", "HubRestartNeeded", "SchemaTooNew",
                        "SchemaTooOld"})
#: The hub faults no retry in the same process can pass (sd:3359): a process keeps the `sd_db` build it
#: loaded, so only a new one, after `repo-sync.sh follow` or `refresh`, gets past them. `HubRestartNeeded`
#: is not one: the hub restarts itself.
BUILD_FAULTS = frozenset({"BuildMismatch", "SchemaTooNew"})
#: The blocker code of a hub fault; the lane puts such an entry back for its next run.
HUB_UNAVAILABLE = "hub_unavailable"
#: A gate whose slot wait ran out at its bound: no check ran, so the lane puts its entry back (pack sd:7412).
GATE_SLOT_WAIT = "gate_slot_wait"
#: A gate that ran and failed: the lane does not put its entry back. The metrics page pins this line.
GATE_FAILED = "gate_failed"
#: The blocker code of a verb off its repository's lane host (sd:3003), also when the ship lock refuses it.
LANE_ELSEWHERE = "lane_elsewhere"


def is_hub_fault(error: BaseException, faults: frozenset[str] = HUB_FAULTS) -> bool:
    """Whether `error` is one of `faults`, by default `HUB_FAULTS`, read without importing `sd_db`.

    A `Fenced` is a hub fault only when Tailscale named no node (`cause` `tailscale`), which passes; a demotion,
    or a hub too old to say, lasts (sd:16241). The hub refuses it before the write or its commit, so none landed.
    """
    names = {kind.__name__ for kind in type(error).__mro__ if kind.__module__.startswith("sd_db.")}
    return bool(names & faults) or (faults is HUB_FAULTS and "Fenced" in names
                                    and getattr(error, "cause", None) == "tailscale")


def failure(phase: str, error: Exception) -> dict:
    detail = getattr(error, "workflow", None)
    if detail is None:
        detail = blocked("prerequisite_failed", "policy", "Inspect the error and resolve the failed prerequisite.")
        if is_hub_fault(error):
            detail = blocked(HUB_UNAVAILABLE, "runtime", "Retry this command when the sd hub answers again, "
                             "or after the migration the error names.", state="retryable_failure")
        if getattr(error, "code", None) == LANE_ELSEWHERE:  # the ship lock's refusal; the lane reads it as a move
            detail = blocked(LANE_ELSEWHERE, "runtime", "Run it on the lane host, or move the lane back.",
                             state="operator_decision")
        if isinstance(error, (OSError, subprocess.SubprocessError)):
            detail = blocked("execution_failed", "runtime", "Restore the local runtime, then retry this command.",
                             state="retryable_failure")
    return {**getattr(error, "details", {}), "ok": False, "manualRequired": True, "error": str(error),
            "workflow": {"schema_version": 1, "phase": phase, **detail}}


def success(phase: str, *, observed_only: bool = False) -> dict:
    actions = {"created": "Run sd-ship review with this review ID.",
               "reviewed": "Inspect findings, then prepare or adjudicate this review.",
               "ready_to_send": "Read exact-head CI, then run sd-ship merge with the same identity.",
               "merged": "Triage review findings and complete post-merge closeout. "
                         "Remove this PR's safe branches, stashes, refs and stale worktrees "
                         "after recording their object IDs.",
               "dropped": "Nothing to do: the receipt is gone. If the pull request reopens, "
                          "run sd-ship prepare to start a fresh review."}
    action = ("Run sd-ship reconcile with the same identity." if observed_only and phase == "merged"
              else actions.get(phase, "Continue with the same review identity."))
    return {"schema_version": 1, "phase": phase, "state": "success", "blocker": None, "next_action": action}
