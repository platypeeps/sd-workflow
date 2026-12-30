"""The core's reads and writes of machines and repositories, `APIS`, hosted by the Settings page. The Jobs plugin and the
GitHub plugin's Repos and Checkouts draw them too, so they stay while the built-in plugin Machines is off (sd:16361).

`/api/management` is one reading of v1's repo table, fleet, runner, services and jobs reads. `/api/health/<view>` is one
view's areas, and `/api/health/summary` every area's lamp and the rail badge without waiting on a walker. `part` answers
both, and the Machines page's own views at `/api/machines/<view>` (`plugins/machines/pages/machines.py`).

The writes: the cleanups post /api/health/cleanup (sd:3393), which `health_cleanup` checks against the row's revision
before it prunes, deletes or removes anything. Land (sd:5104) commits a checkout's work per item and enqueues it. Standard
setup (sd:5610) previews and applies the managed-repo standard. Research is the Repos filter `?research=yes|no`, from
`sd_tile.py research`. The `jobs` view is the Jobs plugin's own read, `/api/jobs/schedules` (sd:16360).
Protection and Security are the GitHub page's (`health_screen.GITHUB`)."""

from __future__ import annotations

import re

from .pages import Api


def seams(read) -> dict:
    return {"fleet": read.fleet, "ports": read.ports, "services": read.services, "served_commit": read.served_commit}


def part(read):
    """The summary, or one view's areas (`health_screen.VIEWS`), named by the end of the address."""
    from .. import health_screen

    name = read.path.rsplit("/", 1)[1]
    asked = read.parameters or {}
    # sd:9757: the Machine view takes one `host`, another machine's stored reading; no other read takes a query.
    host = asked.get("host", [""])
    if (set(asked) - ({"host"} if name == "machine" else set()) or len(host) != 1
            or (host[0] and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", host[0]))):
        return 400, {"error": "This machine takes one host, a short host name; no other read takes a query."}
    if name == "summary":
        return health_screen.summary(read.connection, now=read.now, **seams(read))
    # A view gives its read slot back before it waits on a walker (sd:7898); the summary waits on none.
    return health_screen.part(read.connection, name, now=read.now, release=read.release, host=host[0] or None,
                              **seams(read))


def _cleanup(payload, principal):
    from .. import health_cleanup

    return health_cleanup.request(payload)


def _management(read):
    from .. import management_screen
    from ..places import placer

    # `aged`: the page reads once more on a `refreshing` section (management.js), so an aged fleet read is no wait (sd:15865).
    fleet = getattr(read.fleet, "aged", read.fleet)
    doc, area = management_screen.document(read.connection, now=read.now, fleet=fleet, jobs=read.jobs, services=read.services), placer(read.connection)
    for repo in doc.get("repos") or []:
        repo["area"] = area(repo=repo.get("path"))  # the rail's Area pick (sd:15772)
    return doc


def _research(read):
    from .. import reports_screen

    return reports_screen.view("research")


def _land_preview(read):
    from .. import land

    return land.preview(read.connection, read.parameters)


def _land(payload, principal):
    from .. import land

    return land.request(payload)


def _standard_preview(read):
    from .. import standard

    return standard.preview(read.connection, read.parameters)


def _standard(payload, principal):
    from .. import standard

    return standard.request(payload)


APIS = (Api(pattern=r"/api/health/(summary|checkouts)", example="/api/health/summary", read=part, query=True),
        Api("/api/health/cleanup", write=_cleanup),
        Api("/api/management", _management),
        # Research (pack sd:7527): Resources > Research as the Repos filter, the sd-research-kit checkouts and documents.
        Api("/api/management/research", _research),
        # Land (sd:5104): the GET previews, the POST lands; `land` checks the preview's revision before anything moves.
        Api("/api/repos/land/preview", read=_land_preview, query=True), Api("/api/repos/land", write=_land),
        # Standard setup (sd:5610): the GET previews `sd fleet standard`, the POST applies the plan with its digest.
        Api("/api/repos/standard/preview", read=_standard_preview, query=True),
        Api("/api/repos/standard", write=_standard))
