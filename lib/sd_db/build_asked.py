"""The questions that hold a build and the rulings that answer them (sd:13852).

A run asks once, on its lead item (`build_reap.end`, and the round cap's), for the whole bundle. The readers
here follow that question and its answer to every item of the bundle, wherever each builds next.

Part of `build`, split by verb (pack sd:11310); it imports `build_base` only.
"""

from __future__ import annotations

from typing import Any

from .build_base import DESIGN_KIND, SCOPE, asked_since, open_question, rides, work_kind
from .needs_sweep import cap_waits, standing_ruling


def asked(connection, item: int) -> str:
    """`waits on question note #N`, the oldest question on `item` still pending on the operator, whenever asked
    (`open_question`), or "": a fresh build reads it before any worktree, so no builder starts only to skip the
    item (sd:13626). The question of the run that last built it holds it too (`bundle_asked`). A design's own
    questions are `design_waits`'s; a Retry reads only its run's (sd:10819)."""
    found = None if work_kind(connection, item) == DESIGN_KIND else open_question(connection, [item], "", pending=True)
    waiting = f"waits on question note #{found['id']}" if found else bundle_asked(connection, item)
    return f"{waiting}; answer or resolve it, then Build it" if waiting else ""


def run_question(connection, lead: int, ran: str, since: str | None) -> int | None:
    """The note id of run `ran`'s own question on its lead item `lead` that still waits on the operator, or None
    (sd:13852). A run asks once, on its lead (`build_reap.end`, and the round cap's), and its body opens
    `Build run <id>` then `:` or a space: any other question on the lead, the builder's own or one by hand, is
    the lead item's alone and holds no member. `since` None (no run read) finds none."""
    if since is None or not ran:
        return None
    opens = (f"Build run {ran}:", f"Build run {ran} ")
    return next((row["id"] for row in connection.execute(
        "SELECT id, item, body FROM note WHERE kind = 'question' AND item = ? AND timestamp >= ? "
        "AND resolved_at IS NULL ORDER BY id", (lead, since)).fetchall()
        if (row["body"] or "").startswith(opens) and standing_ruling(connection, row) is None), None)


def bundle_asked(connection, item: int) -> str:
    """`waits on question note #N on its bundle's lead sd:M`, while the newest build run `item` rode in (`rides`)
    waits on its own question (`run_question`), or "". The question sits on the lead alone (sd:13852), so each path
    that builds a member apart from its bundle's Retry, or releases it, asks here before it writes: a fresh
    Build, auto-pickup, a Drop, a member that moved repository, and the run's end for one it skipped."""
    ran = _rode(connection, item)
    waits = ran and run_question(connection, ran["item"], ran["id"], asked_since(connection, ran["build"], ran["run"]))
    return f"waits on question note #{waits} on its bundle's lead sd:{ran['item']}{cap_waits(connection, waits)}" if waits else ""


def _rode(connection, item: int, *, besides: int | None = None):
    """The newest build run `item` rode in (`rides`), with its lead's item, or None; `besides` leaves out the
    runs of that bundle's build."""
    return connection.execute(
        f"SELECT runner_run.id, runner_run.build, runner_run.run, lead.item FROM runner_run JOIN build ON {rides()} "
        "JOIN build AS lead ON lead.id = runner_run.build WHERE build.item = ? AND build.scope = ? "
        "AND runner_run.build IS NOT ? "
        "ORDER BY runner_run.created_at DESC, runner_run.run DESC, runner_run.build DESC LIMIT 1",
        (item, SCOPE, besides)).fetchone()


def carried_rulings(connection, item: int, bundle: int) -> list[Any]:
    """The lead's standing answers to its own question of the newest run `item` rode in outside bundle `bundle`,
    while `item` was not that run's lead: the ruling a member carries once it builds apart (ruling #137151 on
    sd:13852). The run asks on its lead alone (`build_reap.end`), so the answer is a decision note there, and
    the member's own brief read only its own items' notes. Read from the run history, not from the path that
    moved it out, so every path carries it: a Retry that builds it fresh, a Build or auto-pickup of it, a Drop.
    Never a round cap's answer: it rules that build's numbered blockers in its own ruling round (`cap_answer`),
    which another build cannot run, and read as a plain ruling it put the lead's fixes on the member's branch."""
    from . import needs_sweep  # noqa: PLC0415
    from .build_run_judge import standing_rulings  # noqa: PLC0415
    ran = _rode(connection, item, besides=bundle)
    if ran is None or ran["item"] == item:
        return []
    opens = (f"Build run {ran['id']}:", f"Build run {ran['id']} ")
    asked = {row["id"] for row in connection.execute(
        "SELECT id, body FROM note WHERE kind = 'question' AND item = ?", (ran["item"],))
        if (row["body"] or "").startswith(opens) and not needs_sweep.CAP_QUESTION.match(row["body"] or "")}
    if not asked:
        return []
    return [note for note in standing_rulings(connection.execute(
        "SELECT id, item, body, timestamp FROM note WHERE item = ? AND kind = 'decision' ORDER BY id",
        (ran["item"],)).fetchall())
        if (answer := needs_sweep.RULING.match(note["body"] or "")) and int(answer[1]) in asked]
