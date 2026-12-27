"""The review kind a branch asks for: the plain review, or the lens its repository declares (sd:13401).

Gate code: prepare, the reuse of a recorded pass and the merge's read call it live against the stored report.
"""

from __future__ import annotations

import pathlib
import sys
from typing import Any

import sd_lib
import sd_review_lenses
from sd_ship_history import ItemHistory, digest, verified_index

#: `branch_lens`'s answer: (known, lens, why).
Kind = tuple[bool, str | None, str]

def tree_of(root: pathlib.Path, commit: str) -> str | None:
    """The tree `commit` holds, or None when git cannot say: what tells a recorded pass that it covers another head."""
    return sd_lib.git_output(["rev-parse", "--verify", "--quiet", f"{commit}^{{tree}}"], root)


def declared_lens(root: pathlib.Path) -> tuple[str | None, Any, Any, str]:
    """The lens the review declaration names, its policy, `sd-review`'s router and why the declaration did not
    read, read through `sd-review`'s validated loader as the docs-only tier reads it (sd:13401).

    A declaration that does not read is unknown, never one that names no lens (sd:14037): its policy is None
    and the last field says why. `branch_lens` and every other reader check that before the lens."""
    review = sd_lib.sibling("sd_review_policy_ship_gate", "sd-review")
    try:
        policy, _source = review.load_policy(root)
    except Exception as error:  # noqa: BLE001 - any fault is unknown; the caller reads the None policy
        return None, None, review.sd_route, " ".join(f"{type(error).__name__}: {error}".split())[:300]
    return policy.get("lens"), policy, review.sd_route, ""


def branch_lens(root: pathlib.Path, base: str | None, head: str = "HEAD") -> Kind:
    """`(known, lens, why)`: the lens the review declaration names when it stands for this branch's review
    (sd:13401), else None; whether that read; and why it did not.

    Every path the branch changes from its fork from `origin/<base>` to `head` must be research prose
    (`sd_review_lenses.lens_covers`: no design record, nothing that steers agents) and outside the policy's
    `never_skip`. The names are listed unquoted (`-z`), as `review_tier` lists them, so the two rules judge one
    list (round 3 of build/sd-3728). A declaration that did not read, or a declared lens whose branch diff did
    not list, is unknown, never plain: no receipt of either kind stands for it (round 5 there; sd:14037).

    The kind is judged over the change the reviewer reads, so the fork is read now. A record that names no base
    branch (a no-item record) is measured against the ref `sd-review --scope branch` measures a branch against
    (`sd_lib.branch_base`), never a fork it stored: once the base moves and the branch catches up, a code file
    the branch puts back as it was at the stored fork lists nothing from there, and the lens read a branch that
    changes code (lead review of build/sd-4289). A base that does not read is unknown too."""
    lens, policy, route, unread = declared_lens(root)
    if policy is None:
        return False, None, f"the review declaration did not read ({unread})"
    if not lens:
        return True, None, ""
    try:
        against = f"refs/remotes/origin/{base}" if base else sd_lib.branch_base(root)
    except sd_lib.ConfigError as error:
        return False, None, f"the base it is measured against did not read ({' '.join(str(error).split())[:300]})"
    fork = sd_lib.git_output(["merge-base", head, against], root)
    changed = sd_lib.git_output(["diff", "--name-only", "--no-renames", "-z", fork, head], root) if fork else None
    if changed is None:
        return False, None, "git could not list the branch to tell which review it asks for"
    paths = sorted(set(filter(None, changed.split("\0"))))
    return True, (lens if (sd_review_lenses.lens_covers(policy, lens, paths)
                           and route._first_match(paths, policy.get("never_skip")) is None) else None), ""


def other_review_kind(root: pathlib.Path, base: str, head: str, lens: Any) -> str | None:
    """Why a receipt of review kind `lens` (None, a plain pass) does not stand for `head`, or None when it does.

    Round 5 of build/sd-3728: the kind must be the review the branch asks for, both ways: a lens pass stands only
    for the prose its declared lens covers, and a plain pass never for a branch that lens reads. A branch git
    cannot list, or a declaration that does not read, is unknown, and no kind stands for it."""
    known, wanted, why = branch_lens(root, base, head)
    if not known:
        return why
    if lens == wanted:
        return None
    return (f"its {lens} lens pass stands only for research prose in a repository whose review declaration "
            "names that lens" if lens is not None else
            f"it is a plain pass, and this branch's review is the declared {wanted} lens")


def evidence_lens(passes: list[dict], additional: bool) -> tuple[bool, str | None]:
    """`(read, lens)` of the evidence a next pass continues: the kind of the pass it verifies, its report's or,
    for a reservation a kill left with none, the kind it was dispatched as (`lens`; in a receipt from before that
    was stored, its switch's target). A reservation that records neither ran the kind before it, so the newest
    pass that records one decides (lane review of build/sd-4289); `(False, None)` when none does."""
    index = verified_index(passes) if additional else None
    for entry in reversed(passes[:None if index is None else index + 1]):
        switch = entry.get("review_kind_switch")
        if isinstance(entry.get("report"), dict):
            return True, entry["report"].get("lens")
        if "lens" in entry:
            return True, entry["lens"]
        if isinstance(switch, dict):
            return True, switch.get("to")
    return False, None


def pass_link(lead: dict) -> dict:
    """The stored pass's `lead_pass`: the lead's reviewed head and the digest of the report verified, {} with none.
    `sd_ship_history.lead_link` checks a receipt by it (sd:15846)."""
    return {"lead_pass": {"head": lead["subject"]["head"], "report_digest": digest(lead)}} if lead else {}


def lead_prior(operation: Any, head: str, lens: str | None, underway: tuple[Any, ...]) -> dict:
    """The lead's pass as the report the lane's first pass verifies `head` from, or {}: the full review (sd:15846).

    It stands when every commit since it changes only design records, docs pages and READMEs
    (`sd_review_lenses.lead_fix_scope`, `pages`). Its open blockers go with it, into a
    full review too (`lead_base`). An item's plain review only: a no-item history, a lens, and a `--restart-review`,
    which asks for a fresh review, are read whole. So is a record already `underway`: a pass stored, a binding
    moved, a retry or an additional request.
    A record or a repository that does not read is unknown, so it is read whole too, and stderr says why."""
    state = operation.state
    if lens is not None or any(underway) or not isinstance(operation.history, ItemHistory) or any(
            "lead_review_head" not in row for row in state.get("superseded_reviews") or []):
        return {}
    try:
        record, since = sd_lib.stored_lead(operation.connection, operation.root, operation.repository, operation.branch)
        if record is None:
            return {}  # `lead_reviewed` said so
        _lens, policy, _route, unread = declared_lens(operation.root)
        if policy is None:
            scope: list[str] | str = unread
        else:
            scope = sd_review_lenses.lead_fix_scope(operation.root, record, head, since,
                                                    f"refs/remotes/origin/{state['base']}", policy, pages=True)
    except Exception as error:  # noqa: BLE001 - unknown, so the full review runs
        record, scope = {}, f"the lead record did not read ({type(error).__name__}: {error})"
    if isinstance(scope, str):
        print(f"sd-ship: full branch review: {scope}", file=sys.stderr)
        return {}
    lead = sd_review_lenses.lead_fix_report(record)
    print(f"sd-ship: verifying the prose since the lead pass of {record['head'][:12]}: {', '.join(scope)}" if lead_base(lead) else
          "sd-ship: full branch review: the lead pass selects an automatic Copilot review, or does not say; "
          f"resuming the findings of its pass of {record['head'][:12]}", file=sys.stderr)
    return lead


def lead_base(lead: dict) -> str | None:
    """The `--base` of a first pass that continues `lead`, its head; None, the whole branch, with no lead or one that
    selects an automatic Copilot review, or does not say: the prose alone selects none (sd:16068). That pass resumes
    `lead`, so no open blocker of it is dropped."""
    return lead["subject"]["head"] if lead and lead["remote_reviews"]["copilot"]["automatic"] is False else None
