"""Watches (sd:6264): the company and product watches, the store's market rows, and the market-watch job that refreshes
them. Refresh all posts /api/jobs/market-watch/retry; Refresh and Add watch post /api/actions/run (watch.refresh,
watch.add). `/watches/<slug>` is one watch's profile page, `watch.html`, which reads `/api/watches/<slug>` (sd:11214)."""

from __future__ import annotations

from . import Api, Page

#: A watch's profile address: its slug, else its id (`watches_screen.SLUG`).
PROFILE = r"/watches/[A-Za-z0-9][A-Za-z0-9._-]{0,99}"


def _profile(read):
    from ... import watches_screen

    return watches_screen.profile(read.connection, read.path.rsplit("/", 1)[1], now=read.now)


def _read(read):
    from ... import watches_screen

    return watches_screen.document(read.connection, now=read.now, jobs=read.jobs)


PAGE = Page(
    section="Watches",
    routes=("/watches",),
    html="watches.html",
    item="sd:6264",
    api=(Api("/api/watches", _read),
         Api(pattern="/api" + PROFILE, example="/api/watches/example-logs", read=_profile)),
    more=((PROFILE, "watch.html"),),
)
