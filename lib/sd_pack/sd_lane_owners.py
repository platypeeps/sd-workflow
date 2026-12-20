"""Who may deliver and merge an entry: a teammate's hold and a `--manual` grant's ownership.

Split from `sd_lane_checks` at its line ceiling (sd:14073); enqueue and
retry call both before anything is queued or pushed.
"""

from __future__ import annotations

import pathlib
from typing import Any

import sd_lib
from sd_lane_base import HUB_UNAVAILABLE, LaneError, lane_git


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

    A `--manual` merge needs this account alone to administer and push the repository; only a row that
    says `auto` lets a co-owned or push-only one merge (`merge_ownership` in `sd-ship`). That merge
    refused after a full prepare; the same answer refuses here, before anything is queued or pushed.
    A question the remote did not answer refuses nothing: merge asks again.
    A hub that did not answer the row read keeps its `HUB_UNAVAILABLE`: the
    row may say `auto`, so that is no ownership refusal (lane review of
    sd:14073). Any other row that did not read as `auto`, a missing one or a
    read that failed, grants nothing, and the refusal names why.
    """
    import sd_lane_train  # noqa: PLC0415 -- the row reader lives above this module; loaded by now

    unread = ""
    try:
        if sd_lane_train.default_runner_merge(root) == "auto":
            return
    except LaneError as error:
        if error.code == HUB_UNAVAILABLE:
            raise
        unread = f" repo.runner_merge did not read as auto: {error}."
    answer = default_ownership(root)
    if answer is None or answer.full or not answer.answered:
        return
    raise LaneError(f"--manual merges only where this account alone owns the repository, and {answer.reason}; "
                    "the runner's merge would refuse it as ownership_refused after a full prepare, so nothing "
                    "was queued or pushed. Set repo.runner_merge to auto with `sd db repo runner-merge <path> "
                    f"auto` if the other pushers are expected, or merge by hand.{unread}", code="ownership_refused")
