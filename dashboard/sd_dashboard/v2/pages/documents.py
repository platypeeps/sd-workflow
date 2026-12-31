"""Documents (sd:2114): the roots and files /documents/<key>/<file> serves. The old listing, kept under /classic/ when
this page took `/documents`, was retired in sd:3402. Pin, Hide and Tag post /api/documents/view (sd:3428), and so do
Rename root and Hide root (sd:3986). Publish to and Publish now are the Publishing plugin's (sd:16364)."""

from __future__ import annotations

from . import Api, Page


def _read(read):
    from ... import documents_screen
    from ...places import placer

    doc, area = documents_screen.document(read.connection, now=read.now), placer(read.connection)
    for root in doc["roots"]:
        root["area"] = area(repo=root["checkout"])
    return doc


def _view(payload, principal):
    from ... import documents_screen

    return documents_screen.request(payload)


PAGE = Page(
    section="Documents",
    routes=("/documents",),
    html="documents.html",
    item="sd:2114",
    api=(Api("/api/documents", _read), Api("/api/documents/view", write=_view)),
    count="/api/documents",
)
