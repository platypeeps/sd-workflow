"""Decide (sd:5781): what waits on a ruling, in two views. Decisions (sd:3012, Today's view until sd:5781) lists each open
question note: `/api/decide/decisions` reads them and `/api/decisions/answer` records a ruling (`decisions`); under them the
last week's rulings group by session, and `/api/decide/decisions/reverse` reopens the question a ruling answered (pack sd:6015). Scoring (sd:3709,
the Review page until sd:5781) is the labelling queue: `/api/decide/review` lists the open batches and their open questions; a
label posts `/api/decide/review/rule` and its undo `/api/decide/review/withdraw`; a batch's labels download from
`/api/decide/review/<item>/export`. Each is `sd_db.review`, the code `sd db review` runs (`review_screen`). Suggest labels
posts `/api/decide/review/suggest` (sd:12212, `review_suggest`): the `fallback` provider role suggests an option for one
selected question, never a label; the read's `suggest` says which provider a press asks, or why none.
Ideas also shows the news leads: `/api/decide/leads` reads them (`triage.leads`, sd:14362), and their bulk Decline posts
Today's `/api/triage/decline`. A blog idea's Accept → piece posts `/api/decide/piece` (sd:15336): `writing.promote`, as
`sd writing promote` runs it, makes the row a Writing piece at Accepted and scaffolds its file.

A built-in plugin since sd:16357. `/api/decisions/answer` stays in the core, on the Tasks page: a plugin outside this
repository answers its pieces' questions there. So do the modules these addresses run (`decisions`, `review_screen`,
`review_suggest`, `triage`), which Today, Briefs and plugins outside this repository read. Off, Tasks lists the ideas and
followups these tabs held (`tasks_screen.decide_queue`)."""

from __future__ import annotations

from sd_dashboard.v2.pages import Api, Page, attention

EXPORT = r"/api/decide/review/([1-9][0-9]{0,18})/export"


def _decisions(read):
    from sd_dashboard import decisions, review_screen
    from sd_dashboard.places import placer
    from sd_db import reads

    # sd:15863: the newest sessions' rulings; `rulings=all` reads every session of the week, and no other query is taken.
    if read.parameters not in ({}, {"rulings": ["all"]}):
        return 400, {"error": "Decisions takes no query but rulings=all, every session's rulings."}
    sessions = None if read.parameters else decisions.RULINGS_SESSIONS
    found, area = decisions.document(read.connection, sessions=sessions), placer(read.connection)
    rows = (*found["decisions"], *found["drafts"], *(ruling for group in found["rulings"] for ruling in group["rulings"]))
    # sd:15863: a row is where Tasks puts its item: the item's own area first, then its repo's (`placer`'s `item=`).
    items = reads.items_by_ids(read.connection, sorted({row["item"] for row in rows}))
    for row in rows:
        row["area"] = area(item=items[row["item"]]) if row["item"] in items else area(repo=row["repo"])
    # The rail badge (sd:3446): the decisions waiting and the questions open to score, the counts on the page's two tabs.
    waiting, scoring = len(found["decisions"]), review_screen.document(read.connection)["attention"]["n"]
    what = " and ".join(word for count, word in ((waiting, "decisions waiting"), (scoring, "questions open")) if count)
    found["attention"] = attention(["caution"] * (waiting + scoring), {"caution": what or "decisions or questions"})
    return found


def _reverse(payload, principal):
    from sd_dashboard import decisions

    return decisions.reverse_request(payload)


def _read(read):
    from sd_dashboard import review_screen
    from sd_db import operations

    # The weekly advisory sweep (sd:9505) rides on Scoring's read, not the badge's: only the page reads its log.
    # The server passes no jobs backend; launchd's names the logs folder, as on every sibling page.
    jobs = read.jobs or operations.LaunchdBackend()
    from sd_dashboard import review_suggest

    return {**review_screen.document(read.connection),
            "sweeps": review_screen.sweeps(read.connection, getattr(jobs, "logs_dir", None)),
            "suggest": review_suggest.available(read.connection)}


def _leads(read):
    from sd_dashboard import triage

    return triage.leads(read.connection, now=read.now)


def _export(read):
    import re

    from sd_dashboard import review_screen

    item = int(re.fullmatch(EXPORT, read.path)[1])
    if item > review_screen.MAX_ID:
        return 400, {"error": "No such batch."}
    return review_screen.export(read.connection, item)


def _rule(payload, principal):
    from sd_dashboard import review_screen

    return review_screen.rule_request(payload)


def _suggest(payload, principal):
    from sd_dashboard import review_suggest

    return review_suggest.request(payload)


def _piece(payload, principal):
    import re

    from sd_dashboard import review_screen
    from sd_db import reads, writing

    slug = payload.get("slug")
    if (set(payload) - {"slug"} != {"item", "revision"} or type(payload["item"]) is not int
            or not 1 <= payload["item"] <= review_screen.MAX_ID
            or not isinstance(payload["revision"], str) or not re.fullmatch(r"[a-f0-9]{64}", payload["revision"])
            or slug is not None and not isinstance(slug, str)):
        raise ValueError("Send the idea's item, the revision the page read and, if you like, a slug.")
    def write(connection):
        # The piece lands in the idea's own repository, the plugin's that filed it; a row with none takes the one
        # repository that registers pieces. The revision check in `promote` refuses a row that moved since this read.
        found = reads.item_by_id(connection, payload["item"])
        # A blank slug is the title's (`writing._slug`); the library refuses one that is not YEAR/SLUG-safe.
        return writing.promote(connection, payload["item"], slug=(slug or "").strip() or None,
                               repo=found["repo"] if found else None, who=principal,
                               expected_revision=payload["revision"])

    return write


def _withdraw(payload, principal):
    from sd_dashboard import review_screen

    return review_screen.withdraw_request(payload)


PAGE = Page(
    section="Decide",
    routes=("/decide",),
    html="decide.html",
    item="sd:5781",
    api=(Api("/api/decide/decisions", _decisions, query=True), Api("/api/decide/decisions/reverse", write=_reverse),
         Api("/api/decide/review", _read), Api(pattern=EXPORT, example="/api/decide/review/7/export", read=_export),
         Api("/api/decide/review/rule", write=_rule), Api("/api/decide/review/withdraw", write=_withdraw),
         Api("/api/decide/review/suggest", write=_suggest), Api("/api/decide/leads", _leads),
         Api("/api/decide/piece", write=_piece)),
    count="/api/decide/decisions",
    live=True,
)
