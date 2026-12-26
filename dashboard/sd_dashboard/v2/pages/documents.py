"""Documents (sd:2114): the roots and files /documents/<key>/<file> serves. The old listing, kept under /classic/ when
this page took `/documents`, was retired in sd:3402. Pin, Hide and Tag post /api/documents/view (sd:3428), and so do
Rename root and Hide root (sd:3986). Publish to posts /api/documents/publish, its untick /api/documents/unpublish (sd:5489), and Publish now /api/documents/publish-now,
whose run state is read at /api/documents/publish-now/<id> (sd:5102). The Books view reads /api/documents/books
(sd:6260): the vault's learning rows that are books or articles; the Videos view reads /api/documents/videos (sd:6261)."""

from __future__ import annotations

from . import Api, Page


def _read(read):
    from ... import documents_screen
    from ...places import placer

    doc, area = documents_screen.document(read.connection, now=read.now), placer(read.connection)
    for root in doc["roots"]:
        root["area"] = area(repo=root["checkout"])
    return doc


def _learning(read, view: str):
    """The Books or Videos read, each row with its area: the item's own (`fields.area`), else its repo's (sd:15772)."""
    from ... import learning_screen
    from ...places import placer

    doc, area = getattr(learning_screen, view)(read.connection, now=read.now), placer(read.connection)
    for row in doc["rows"]:
        row["area"] = area(repo=row.pop("repo"), own=row.pop("own"))
    return doc


def _books(read):
    return _learning(read, "books")


def _all(read):
    return _learning(read, "learning")


def _videos(read):
    return _learning(read, "videos")


def _view(payload, principal):
    from ... import documents_screen

    return documents_screen.request(payload)


def _publish(payload, principal):
    from ... import publishing

    return publishing.request(payload)


def _unpublish(payload, principal):
    from ... import publishing

    return publishing.unrequest(payload)


def _drain(payload, principal):
    from ... import publish_drain

    return publish_drain.request(payload)


def _drain_status(read):
    from ... import publish_drain

    return publish_drain.status(read.path.rsplit("/", 1)[1])


PAGE = Page(
    section="Documents",
    routes=("/documents",),
    html="documents.html",
    item="sd:2114",
    api=(Api("/api/documents", _read), Api("/api/documents/learning", _all), Api("/api/documents/books", _books), Api("/api/documents/videos", _videos),
         Api("/api/documents/view", write=_view),
         Api("/api/documents/publish", write=_publish), Api("/api/documents/unpublish", write=_unpublish),
         Api("/api/documents/publish-now", write=_drain),
         Api(pattern=r"/api/documents/publish-now/drain-[A-Za-z0-9._-]+",
             example="/api/documents/publish-now/drain-x-20261018T000000Z", read=_drain_status)),
    count="/api/documents",
)
