"""Tasks (sd:2124): the page's rows and one item's Details, read as v1 /backlog and /item/<id> read them. The page
takes v1's status, age, active, q and page filters, which Operations > Progress linked until sd:3402 (sd:2589). The old /backlog
address is a 404 since sd:11307. The Personal and Work views' Run sweep posts /api/tasks/sweep (sd:5096,
sd:5097), which has the mail plugin start that realm's sweep in the background; GET /api/tasks/sweep/status reads both realms' last runs.
Start next (sd:5107) reads its plan at `/api/tasks/start-next` and posts the items it showed to
`/api/tasks/start-next/run` (`start_next`). The palette's why search (pack sd:6019) reads `/api/why?q=`: a path or a
rule's text, to the items whose pages say why (`why_search`). Build (pack sd:6095) reads its dialog's plan at
`/api/tasks/build/plan?items=1,2` and posts the items it showed, with their revisions, to `/api/tasks/build` (`builds`).
`/api/decisions/answer` records a ruling on a question note (`decisions`, sd:3012): Decide and a plugin's page post it.
An item page's Preview panel posts its four controls to `/api/tasks/preview` (sd:16352, `preview.request`).
The decision queues (pack sd:7527) are one line on Today's Needs you now (sd:8013, `now_screen.triage_rows`)."""

from __future__ import annotations

from . import Api, Page


def _rows(read):
    from ... import tasks_screen

    # sd:15863: Decide asks `decide=1`, the rows its Ideas and Followups list; sd:15881: Tasks asks `done=1` once a view
    # lists the week's done rows. No other query is taken.
    if read.parameters not in ({}, {"decide": ["1"]}, {"done": ["1"]}):
        return 400, {"error": "Tasks takes decide=1, the rows Decide lists, or done=1, the week's done rows too."}
    return tasks_screen.document(read.connection, now=read.now, **dict.fromkeys(read.parameters, True))


def _start_plan(read):
    from ... import start_next

    return start_next.plan(read.connection, now=read.now)


def _start(payload, principal):
    from ... import start_next

    return start_next.request(payload)


def _build_plan(read):
    from ... import builds

    asked = read.parameters.get("items", [])
    if set(read.parameters) - {"items"} or len(asked) != 1:
        return 400, {"error": "Build takes one items: the item ids, comma-separated."}
    try:
        items = builds.items_of([int(part) for part in asked[0].split(",")])
    except ValueError:
        return 400, {"error": "Select one to 50 distinct item ids to build."}
    return builds.plan(read.connection, items, now=read.now)


def _build(payload, principal):
    from ... import builds

    return builds.queue(payload)


def _preview(payload, principal):
    from ... import preview

    return preview.request(payload)


#: An item's page address (sd:11215).
ITEM = r"/items/[1-9][0-9]{0,18}"


def _details(read):
    from ... import tasks_screen

    number = int(read.path.rsplit("/", 1)[1])
    if number > 9223372036854775807:
        return 404, {"error": "No such item."}
    return tasks_screen.details(read.connection, number, now=read.now)


def _why(read):
    from ... import why_search

    asked = read.parameters.get("q", [])
    if set(read.parameters) - {"q"} or len(asked) != 1:
        return 400, {"error": "Search takes one q: a file path or a rule's text."}
    return why_search.search(read.connection, asked[0])


def _sweeps(read):
    from ... import tasks_screen

    return tasks_screen.sweeps()


def _run_sweep(payload, principal):
    from ... import tasks_screen

    return tasks_screen.mail_module("sd_mail_sweep").request(dict(payload))


def _answer(payload, principal):
    from ... import decisions

    return decisions.request(payload)


PAGE = Page(
    section="Tasks",
    routes=("/tasks",),
    html="tasks.html",
    item="sd:2124",
    api=(Api("/api/tasks", _rows, query=True), Api("/api/tasks/start-next", _start_plan), Api("/api/tasks/start-next/run", write=_start),
         Api("/api/tasks/build/plan", _build_plan, query=True), Api("/api/tasks/build", write=_build),
         Api("/api/tasks/preview", write=_preview),
         Api(pattern=r"/api/tasks/[1-9][0-9]{0,18}", example="/api/tasks/1", read=_details),
         Api("/api/tasks/sweep", write=_run_sweep), Api("/api/tasks/sweep/status", _sweeps),
         Api("/api/why", _why, query=True), Api("/api/decisions/answer", write=_answer)),
    count="/api/tasks",
    live=True,
    # sd:11215: an item's own page, `item.html`, which reads /api/tasks/<id>; every list links an item there (itemHref).
    more=((ITEM, "item.html"),),
)
