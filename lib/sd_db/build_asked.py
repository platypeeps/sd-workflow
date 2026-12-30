"""The questions that hold a build and the rulings that answer them (sd:13852).

A run asks once, on its lead item (`build_reap.end`, and the round cap's), for the whole bundle. The readers
here follow that question and its answer to every item of the bundle, wherever each builds next.

Part of `build`, split by verb (pack sd:11310); it imports `build_base` only.
"""

from __future__ import annotations

import re
from collections.abc import Collection
from typing import Any

from .build_base import (
    BRIEFED,
    DESIGN_KIND,
    SCOPE,
    SKIPPED_ALONE,
    _standing_rulings,
    design_waits,
    open_question,
    rides,
    work_kind,
)
from .needs_sweep import CAP_QUESTION, RULING, cap_waits, standing_ruling
from .writes import add_note

#: An SQL test that a run built row `build`: its own, or its lead's up to the row's `run_count`, which `_open_run`
#: moves for the rows a run takes alone. Not `rides`: a Fix runs on the branch of a member it left out, but its
#: question and ruling are not that member's (sd:14930).
BUILT = ("(runner_run.build = build.id OR (runner_run.build = build.parent "
         "AND runner_run.run <= build.run_count))")


#: How a question of a design's check opens, the design's folder its group (`build_run_build.check_design`).
DESIGN_ASKED = re.compile(r"\ABuild run [0-9a-f]{32}: the design check of (\S+) asks: ")


def asked(connection, item: int) -> str:
    """`waits on question note #N`, the oldest question on `item` still pending on the operator, whenever asked
    (`open_question`), or "": a fresh build reads it before any worktree, so no builder starts only to skip the
    item (sd:13626). The question of a run that built it holds it too (`bundle_asked`), and so does one on a design
    it names (`design_asked`). A design's own questions are `design_waits`'s; a Retry reads only its runs'
    (sd:10819)."""
    found = None if work_kind(connection, item) == DESIGN_KIND else open_question(connection, [item], "", pending=True)
    waiting = f"waits on question note #{found['id']}" if found else (
        bundle_asked(connection, item) or design_asked(connection, item))
    return f"{waiting}; answer or resolve it, then Build it" if waiting else ""


def _rides(connection, item: int) -> tuple[list[Any], list[Any]]:
    """The runs `item` rode in (`rides`), newest first as `_rode` reads them, `built` on each that built it
    (`BUILT`), and those that delivered it: a Fix ships the branch of a member it left out, so it delivers one
    it did not build (lane review of build/sd-4582)."""
    rows = connection.execute(
        f"SELECT runner_run.id, runner_run.build, runner_run.run, runner_run.created_at, runner_run.outcome, "
        f"build.id AS row, build.status, build.result, lead.item, {BUILT} AS built "
        f"FROM runner_run JOIN build ON {rides()} JOIN build AS lead ON lead.id = runner_run.build "
        "WHERE build.item = ? AND build.scope = ? "
        "ORDER BY runner_run.created_at DESC, runner_run.build DESC, runner_run.run DESC", (item, SCOPE)).fetchall()
    return rows, [row for row in rows if row["outcome"] == "done" and row["status"] == "done"]


def delivered_since(connection, item: int, run: str) -> bool:
    """Whether a run delivered `item` (`_rode`) at or after run `run`, in `_rode`'s order: what `run` asked
    ruled work that shipped (sd:14952). A run no row holds counts as before it."""
    landed = _rides(connection, item)[1]
    if not landed:
        return False
    asked = connection.execute("SELECT created_at, build, run FROM runner_run WHERE id = ?", (run,)).fetchone()
    return asked is None or tuple(asked) <= (landed[0]["created_at"], landed[0]["build"], landed[0]["run"])


def _rode(connection, item: int, *, besides: int | None = None) -> list[Any]:
    """The build runs that built `item` (`BUILT`) since the last that delivered it, newest first, each with its
    lead's item; `besides` leaves out the runs of that bundle's build. Every one, not the newest: a later run
    of the bundle that blocked before its builder asked nothing, and hid the run that did. A run that ended
    `done` with the item's row `done` landed its work (`build_lane.enqueued`), so it ends the read: what an
    older run asked ruled work that shipped, and a later build of the item is new work. Within one second
    the newer build is the later run, then its higher run: a run number counts inside one build, so read
    first it put a delivered second run ahead of the fresh build that followed it. A delivered row stays in
    its bundle, so a later run of its lead (a Retry of the lead it was delivered beside) rides it too: that
    run's work and question are the lead's, never the delivered row's (blocker 1 of ruling #140985). Every
    delivered row, not the newest: a Retry of an older bundle that delivered it rides it too (sd:14931). A run
    that skipped the row (`SKIPPED_ALONE`) built none of it: its round-cap question holds no fresh build of the
    item (review of build/sd-4688, sd:15286)."""
    rows, landed = _rides(connection, item)
    delivered = {row["row"] for row in landed}
    rode: dict[str, Any] = {}
    for row in rows:
        if landed and row is landed[0]:
            break
        if (row["built"] and row["build"] != besides and row["row"] not in delivered
                and not (row["result"] or "").startswith(f"{SKIPPED_ALONE}{row['id']}:")):
            rode.setdefault(row["id"], row)
    return list(rode.values())


def _asked_by(connection, runs: list[Any]) -> list[Any]:
    """The questions the runs `runs` (`_rode`) asked, oldest first, each on its run's lead. A run asks once, on
    its lead (`build_reap.end`, and the round cap's), and the body opens `Build run <id>` then `:` or a space:
    any other question on a lead, its builder's own or one by hand, is that item's alone and holds no member."""
    opens: dict[int, tuple[str, ...]] = {}
    for ran in runs:
        opens[ran["item"]] = (*opens.get(ran["item"], ()), f"Build run {ran['id']}:", f"Build run {ran['id']} ")
    return sorted((row for lead, starts in opens.items() for row in connection.execute(
        "SELECT id, item, body, resolved_at FROM note WHERE kind = 'question' AND item = ?", (lead,))
        if (row["body"] or "").startswith(starts)), key=lambda row: row["id"])


def bundle_asked(connection, item: int, *, passing: int | None = None) -> str:
    """`waits on question note #N`, and ` on its bundle's lead sd:M` when it sits on another item, while a run
    `item` rode in (`_rode`) waits on its own question (`_asked_by`), or "". The question sits on the lead alone
    (sd:13852), so each path that builds an item of the bundle asks here before it writes: the bundle's Retry
    and a Drop of the lead's item, and each one that builds a member apart or releases it, a fresh Build,
    auto-pickup, a Drop, a member that moved repository, and the run's end for one it skipped. `passing`: the
    one question note a round-cap split resolves in its own writes (`cap_question`, sd:15113)."""
    waits = _first_open(connection, [row for row in _asked_by(connection, _rode(connection, item))
                                     if row["id"] != passing])
    if waits is None:
        return ""
    where = "" if waits["item"] == item else f" on its bundle's lead sd:{waits['item']}"
    return f"waits on question note #{waits['id']}{where}{cap_waits(connection, waits['id'])}"


def _first_open(connection, questions: list[Any]) -> Any | None:
    """The first of `questions` that still waits on the operator: not resolved, and no ruling on it stands."""
    return next((row for row in questions
                 if row["resolved_at"] is None and standing_ruling(connection, row) is None), None)


def _design_questions(connection, item: int) -> list[Any]:
    """The questions the checks of the designs `item` names asked, oldest first, on whichever item of its repository
    led the build that checked. A design is checked once for all of them (`design_checked`), so what the check asked
    is each one's, though it never rode in that build (sd:16479)."""
    from .build_claim import designs  # noqa: PLC0415 -- it imports this module
    named = designs(connection, item)
    return [row for row in connection.execute(
        "SELECT note.id, note.item, note.body, note.resolved_at FROM note JOIN item ON item.id = note.item "
        "WHERE item.repo = (SELECT repo FROM item WHERE id = ?) AND note.kind = 'question' "
        "AND note.body LIKE 'Build run %: the design check of %' ORDER BY note.id", (item,))
        if (check := DESIGN_ASKED.match(row["body"])) and check[1] in named] if named else []


def design_asked(connection, item: int) -> str:
    """`waits on question note #N on sd:M` while a check of a design `item` names waits on its question, or "". It
    holds a fresh build alone (`asked`, `design_check`): a Retry's branch holds work begun on the design as it was."""
    waits = _first_open(connection, _design_questions(connection, item))
    return f"waits on question note #{waits['id']} on sd:{waits['item']}" if waits else ""


def run_cap_question(connection, lead: int, run: str) -> int | None:
    """The open round-cap question build run `run` asked on its lead item `lead` (`cap_question`), or None: a
    member the run skipped carries no blocker it rules, so it does not hold that member (sd:15286)."""
    mark = f"Build run {run}: "
    return next((row["id"] for row in connection.execute(
        "SELECT id FROM note WHERE item = ? AND kind = 'question' AND resolved_at IS NULL "
        "AND substr(body, 1, ?) = ? ORDER BY id", (lead, len(mark), mark))
        if cap_question(connection, row["id"], lead, run)), None)


def cap_question(connection, note: int, lead: int, run: str) -> bool:
    """Whether `note` is the round-cap question build run `run` asked on its lead `lead`, still open and with no
    standing ruling: the one question a round-cap split passes over and resolves (sd:15113)."""
    row = connection.execute("SELECT id, item, body, resolved_at FROM note WHERE id = ? AND kind = 'question'",
                             (note,)).fetchone()
    body = (row["body"] or "") if row else ""
    return (row is not None and row["item"] == lead and row["resolved_at"] is None and bool(run)
            and body.startswith(f"Build run {run}: ") and CAP_QUESTION.match(body) is not None
            and standing_ruling(connection, row) is None)


def own_asked(connection, items: list[int], since: str, passing: int) -> set[int]:
    """The items of `items` with a question of their own since `since` that still waits on the operator, the
    note `passing` aside: the members a round-cap split neither builds alone nor keeps (sd:15113)."""
    return {row["item"] for row in connection.execute(
        "SELECT id, item FROM note WHERE kind = 'question' AND resolved_at IS NULL AND id != ? AND timestamp >= ? "
        f"AND item IN ({', '.join('?' for _ in items)})", (passing, since, *items)).fetchall()
        if standing_ruling(connection, row) is None}


def cap_asked(connection, item: int, builds: Collection[int]) -> list[Any]:
    """The round-cap questions the runs of `builds` that `item` rode in asked (`_rode`, `_asked_by`), oldest
    first, each on its run's lead: a member built apart from its lead finds its held bundle's cap answer here,
    and no other bundle's (pack sd:14933)."""
    runs = [ran for ran in _rode(connection, item) if ran["build"] in builds]
    return [row for row in _asked_by(connection, runs) if CAP_QUESTION.match(row["body"] or "")]


def carried_rulings(connection, item: int, bundle: int) -> list[Any]:
    """The standing answers to the questions of the runs `item` rode in outside bundle `bundle` (`_rode`,
    `_asked_by`), each a decision note on that run's lead: the rulings an item carries once it builds apart
    from the bundle that was asked (ruling #137151 on sd:13852). The run asks on its lead alone
    (`build_reap.end`), for the whole bundle, and a brief reads its own items' notes inside its build's window:
    the answer is on another item for a former member, and before the window for a former lead. So every item
    of the asked bundle carries it, its lead too. Read from the run history, not from the path that moved the
    item, so every path carries it: a Retry that builds it fresh, a Build or auto-pickup of it, a Drop.
    Never a round cap's answer: it rules that build's numbered blockers in its own ruling round (`cap_answer`),
    which another build cannot run, and read as a plain ruling it put the lead's fixes on the member's branch.
    Beside them, the answers on each design `item` names, whichever item's build checked it (`_design_questions`)."""
    from .build_run_judge import standing_rulings  # noqa: PLC0415
    asked = {row["id"]: row["item"] for row in _asked_by(connection, _rode(connection, item, besides=bundle))
             if not CAP_QUESTION.match(row["body"] or "")}
    asked |= {row["id"]: row["item"] for row in _design_questions(connection, item)}
    leads = sorted(set(asked.values()))
    if not leads:
        return []
    return [note for note in standing_rulings(connection.execute(
        f"SELECT id, item, body, timestamp FROM note WHERE item IN ({', '.join('?' for _ in leads)}) "
        "AND kind = 'decision' ORDER BY id", leads).fetchall())
        if (answer := RULING.match(note["body"] or "")) and asked.get(int(answer[1])) == note["item"]]


def _asked(connection, members: list[dict], since: str | None) -> dict[int, int]:
    """The note id of each member item's question asked since the retried run's claim (`asked_since`) that still
    waits on the operator (sd:10819): Retry leaves such a member out, parked. A question from before the build
    did not stop that run from building the item, so it holds no Retry either; no run read (None), none holds.
    The run's own question on the lead is not read here: Retry and Drop refuse on it first (sd:13852)."""
    if since is None:
        return {}
    return {member["item"]: found["id"] for member in members
            if (found := open_question(connection, [member["item"]], since, pending=True))}


def note_brief(connection, item: int, ident: str) -> None:
    """Record the standing rulings a brief sent now carries for the design item `item` (`briefed`)."""
    carried = " ".join(f"#{ruling['id']}" for ruling in _standing_rulings(connection, item)) or "none"
    add_note(connection, item, "comment", f"{BRIEFED} {carried} (build run {ident})")


def design_rulings(connection, item: int) -> list[str]:
    """The standing ruling of each question on the design item `item`, oldest question first: the newest ruling
    that no reversal or withdrawal took back (`needs_sweep.standing_ruling`), never one before it."""
    return [ruling["body"] for ruling in _standing_rulings(connection, item)]


def waits_on_operator(connection, item: int, since: str) -> bool:
    """Whether `item` waits on the operator at delivery: a question since `since` (`open_question`), or a design
    whose ruling was taken back, whenever its question was asked, or replaced since its brief (`design_waits`)."""
    return (open_question(connection, [item], since) is not None
            or design_waits(connection, item, delivered=True) is not None)
