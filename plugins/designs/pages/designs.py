"""Designs (sd:2126): the ui-design checkout's drawn pages, their screenshots and the briefs with no page yet. The old
listing, kept under /classic/, was retired in sd:3402; the files themselves answer under the read's `served` address. Hide and Unhide post
/api/designs/view (sd:3447), the view state Documents' Hide writes.

A built-in plugin since sd:16320. `sd_dashboard.designs` stays in the core, as Studio and the lane's screenshots resolve
their files by its rules."""

from __future__ import annotations

from datetime import datetime

from sd_dashboard.v2.pages import Api, Page


def _read(read):
    from sd_dashboard import designs
    from sd_dashboard.places import placer

    doc = designs.with_views(designs.ledger(now=datetime.fromisoformat(read.now.replace("Z", "+00:00"))), read.connection)
    area = placer(read.connection)
    # A product named as an area is that area's; every other one is the design checkout's (sd:15772).
    for product in doc["products"]:
        product["area"] = area(repo=doc["root"], own=product["name"])
    # Where the files answer (sd:15861): the page opens each one under it, and only a read with a session gets here.
    return {**doc, "served": designs.served()}


def _view(payload, principal):
    from sd_dashboard import designs

    return designs.request(payload)


def _file(read):
    """One file from the ui-design checkout, at its path in the tree.

    A page gets the sandboxing policy; an asset keeps the dashboard's policy and relaxes only its resource policy, so
    the sandboxed page may load it. The route takes no session, as a sandboxed mockup's own loads carry no cookie: the
    address's token stands in (sd:15861), and a request without it gets the 404 of every other miss."""
    from sd_dashboard import designs

    path = designs.unlocked(read.path.removeprefix("/designs/"))
    found = None if path is None else designs.resolve(path)
    if found is None:
        return 404, "No such design file."
    target, kind = found
    try:
        body = designs.read(target)
    except OSError as problem:
        return 503, str(problem)
    if kind.startswith("text/html"):
        return 200, body, kind, {"Content-Security-Policy": designs.POLICY}
    return 200, body, kind, designs.FONT_HEADERS if kind.startswith("font/") else designs.ASSET_HEADERS


PAGE = Page(
    section="Designs",
    routes=("/designs",),
    html="designs.html",
    item="sd:2126",
    api=(Api("/api/designs", _read), Api("/api/designs/view", write=_view)),
    raw=(Api(pattern="/designs/.*", example="/designs/a.html", read=_file, query=True, session=False),),
    count="/api/designs",
)
