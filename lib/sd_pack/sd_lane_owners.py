"""Who may deliver and merge an entry: a teammate's hold and a `--manual` grant's ownership.

Split from `sd_lane_checks` at its line ceiling (sd:14073); enqueue and
retry call both before anything is queued or pushed.
"""

from __future__ import annotations

import pathlib
from typing import Any

import sd_lib
from sd_lane_base import HUB_UNAVAILABLE, LaneError, lane_git


def entry_slices(connection: Any, entry: dict[str, Any], commits: list[tuple[str, str]],
                 parents: dict[str, tuple[str, ...]]) -> dict[str, list[int]]:
    """`entry`'s `slices`, or {}: the members of the build on its branch whose work it lands and whose item its merge
    leaves open (`build.branch_slices`), so a watch, a claim and a second enqueue find each (sd:16349). An item a
    delivering claim names is closed, and no slice."""
    import sd_ship_body  # noqa: PLC0415
    sd_lib.import_sd_db()
    from sd_db import build  # noqa: PLC0415
    found = build.branch_slices(connection, entry["branch"], sd_ship_body.cited_ids(entry["body"], commits, parents),
                                sd_ship_body.trailer_refs(commits, parents))
    closing = {entry["item"], *entry["closes"]} if entry["claim"] == "deliver" else set()
    slices = [item for item in found if item not in closing]
    return {"slices": slices} if slices else {}


def refuse_teammate(connection: Any, entry: dict[str, Any]) -> None:
    """Refuse an entry delivering an item an open teammate run holds (`sd_ship_body.refuse_teammate_held`, pack sd:7221):
    the claimed item, each `--item` and each cited close; `sd-ship merge` checks the set again before it publishes.
    The set is `reads.lane_delivered`, which `teammate.start` reads the other way round (pack sd:7288)."""
    import sd_ship_body  # noqa: PLC0415
    sd_lib.import_sd_db()  # every caller holds an sd_db connection, so this finds it
    from sd_db.reads import lane_delivered  # noqa: PLC0415
    from sd_ship_remote import Refusal  # noqa: PLC0415
    try:
        sd_ship_body.refuse_teammate_held(connection, lane_delivered(entry))
    except Refusal as error:
        raise LaneError(f"{error}; {error.workflow['next_action']} Nothing was queued.",
                        code=error.workflow["blocker"]["code"]) from None


def refuse_unplanned(connection: Any, entry: dict[str, Any]) -> None:
    """Refuse an entry delivering an item that names a docs/work design with no failure table (sd:15858, sd:15879):
    the supervisor's rule (`build_run_lane.unplanned`), which a lead's own enqueue skipped. `refuse_teammate`'s set,
    read at the entry's head in its worktree; a branch that does not read refuses too."""
    sd_lib.import_sd_db()
    from sd_db import build_run_lane  # noqa: PLC0415
    from sd_db.build_run_judge import Unread  # noqa: PLC0415
    from sd_db.reads import lane_delivered  # noqa: PLC0415
    try:
        bare = build_run_lane.unplanned(connection, lane_delivered(entry), entry["body"],
                                        ["git", "-C", entry["worktree"]], entry["expected_head"])
    except Unread as error:
        raise LaneError(f"the failure-table check did not read the branch: {error}. Nothing was queued.") from None
    if bare:
        raise LaneError(f"{bare[0]}. Nothing was queued.")


def refuse_delivered(connection: Any, entry: dict[str, Any]) -> None:
    """Both refusals `enqueue_entry` asks of what an entry delivers, in its one hub call before the push."""
    refuse_teammate(connection, entry)
    refuse_unplanned(connection, entry)


def default_ownership(root: pathlib.Path) -> Any:
    """What the remote said of `origin`'s repository when merge's ownership check refuses it, else None.

    Merge's own question (`GitHub.owned`), so the two cannot differ: it names
    the repository `origin` names, reads every page of who may push, and asks
    whatever `mode:` line the checkout holds. A placeholder left to `gh` is
    filled from `GH_REPO`, `gh repo set-default` or another remote, and that
    repository's rights are not this one's (review of sd:14073).
    Read at the call, so a suite can replace it, as `default_runner_merge` is."""
    import sd_ship_remote  # noqa: PLC0415 -- the GitHub client loads only for this read

    try:
        api = sd_ship_remote.GitHub(root, sd_ship_remote.slug(lane_git(root, "config", "--get", "remote.origin.url")
                                                              or ""))
    except sd_ship_remote.Refusal:
        return None  # an origin that names no GitHub repository has no lane: `queue_for` refused it
    try:
        api.owned()
    except sd_ship_remote.Refusal:
        return api.answer
    return None


def refuse_unowned_manual(root: pathlib.Path) -> None:
    """Refuse a `--manual` grant the runner's merge would refuse as `ownership_refused` (sd:13125).

    The rule is merge's (`merge_ownership` in `sd-ship`), before anything is queued or pushed: a
    written `guest` mode has no merge authority, and a mode line that does not read fails merge too.
    Then the remote's answer: owned merges; a row that says `auto` stands in only for other pushers
    or for push without admin, never for a fork or no push right. A question the remote did not
    answer refuses nothing: merge asks again. A hub that did not answer the row read keeps its
    `HUB_UNAVAILABLE`: the row may say `auto`, so that is no ownership refusal (lane review of
    sd:14073). Any other row that did not read as `auto` grants nothing, and the refusal names why.
    """
    import sd_lane_train  # noqa: PLC0415 -- the row reader lives above this module; loaded by now

    hint, unread = "merge by hand", ""
    try:
        why = "guest mode has no merge authority" if sd_lib.written_mode(root) == "guest" else ""
    except sd_lib.ConfigError as error:
        why = f"its mode line does not read: {error}"
    if not why:
        auto = False
        try:
            auto = sd_lane_train.default_runner_merge(root) == "auto"
        except LaneError as error:
            if error.code == HUB_UNAVAILABLE:
                raise
            unread = f" repo.runner_merge did not read as auto: {error}."
        answer = default_ownership(root)
        if answer is None or answer.full or not answer.answered:
            return
        if sd_lib.coownership_only(answer) or sd_lib.push_only(answer):
            if auto:
                return
            hint = ("set repo.runner_merge to auto with `sd db repo runner-merge <path> auto` if the other "
                    "pushers are expected, or merge by hand")
        why = answer.reason
    raise LaneError(f"--manual merges only where this account may merge the repository, and {why}; the "
                    "runner's merge would refuse it as ownership_refused after a full prepare, so nothing "
                    f"was queued or pushed. To land it, {hint}.{unread}", code="ownership_refused")
