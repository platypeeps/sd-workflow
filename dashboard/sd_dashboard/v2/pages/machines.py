"""Machines (sd:15977): are the machines well? One page of four views, which were Health's and Management's until then.
Overview and Sessions read `/api/management`: one reading of v1's repo table, fleet, runner, services and jobs reads, which
the GitHub plugin's Repos page draws too. This machine and Services read `/api/health/<view>`, one view's areas, and
`/api/health/summary`, every area's lamp and the rail badge without waiting on a walker; `/api/health` is every area in one
document. The GitHub plugin's Checkouts reads `/api/health/<view>` as well, so each API keeps the name its data
had (docs/plugins.md, the core scripts a plugin loads); the `jobs` view is the Jobs plugin's own read (sd:16360).

Health's writes: its cleanups post /api/health/cleanup (sd:3393), which `health_cleanup` checks against the row's revision
before it prunes, deletes or removes anything; its service rows' Restart and Start post `/api/services/<label>/<action>`,
the route `sd services` shares (sd:3707). The page writes no vault note (sd:5134), and its vault mirror rows are gone
(sd:11255). This machine draws `/api/health/toolbox` too, the other agents and drift (`sd_tile.py toolbox`), less its
Containers table (the Containers area has those, richer) and its Cron jobs table (sd:15783: Schedules lists those jobs).
Protection and Security are the GitHub page's (`health_screen.GITHUB`).

Management's writes: Land (sd:5104) commits a checkout's work per item and enqueues it. Standard setup (sd:5610) previews
and applies the managed-repo standard. End session (sd:5126) ends a Claude session on this Mac. Research is the Repos
filter `?research=yes|no`, from `sd_tile.py research`."""

from __future__ import annotations

import re

from . import Api, Page


def _seams(read) -> dict:
    return {"fleet": read.fleet, "ports": read.ports, "services": read.services, "served_commit": read.served_commit}


def _read(read):
    from ... import health_screen

    return health_screen.document(read.connection, now=read.now, release=read.release, **_seams(read))


def _part(read):
    """`/api/health/summary`, or one view's areas at `/api/health/<view>`; another name is a 404."""
    from ... import health_screen

    name = read.path.rsplit("/", 1)[1]
    asked = read.parameters or {}
    views = [view for view, *_ in health_screen.VIEWS if view != "jobs"]  # the Jobs plugin's, with its schedules (sd:16360)
    if name not in views and name != "summary":
        return 404, {"error": f"Health has no view {name!r}: it has summary, {', '.join(views)}."}
    # sd:9757: the Machine view takes one `host`, another machine's stored reading; no other read takes a query.
    host = asked.get("host", [""])
    if (set(asked) - ({"host"} if name == "machine" else set()) or len(host) != 1
            or (host[0] and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", host[0]))):
        return 400, {"error": "This machine takes one host, a short host name; no other read takes a query."}
    if name == "summary":
        return health_screen.summary(read.connection, now=read.now, **_seams(read))
    # A view gives its read slot back before it waits on a walker (sd:7898); the summary waits on none.
    return health_screen.part(read.connection, name, now=read.now, release=read.release, host=host[0] or None,
                              **_seams(read))


def _toolbox(read):
    """The tile Management > Machine drew (pack sd:7527), less its Containers heading and table (sd:11202) and its Cron
    jobs ones (sd:15783): the Containers area and Jobs > Schedules hold the same rows."""
    from ... import reports_screen

    found = reports_screen.view("toolbox")
    if not isinstance(found, dict):
        return found
    sections, skip = [], False
    for section in found["sections"]:
        if "heading" in section:
            skip = section["heading"] in ("Containers", "Cron jobs")
        if not skip:
            sections.append(section)
    figures = [{"figures": [pair for pair in section["figures"] if pair[0] != "containers"]} if "figures" in section
               else section for section in sections]
    return {**found, "sections": figures}


def _cleanup(payload, principal):
    from ... import health_cleanup

    return health_cleanup.request(payload)


def _management(read):
    from ... import management_screen
    from ...places import placer

    # `aged`: the page reads once more on a `refreshing` section (management.js), so an aged fleet read is no wait (sd:15865).
    fleet = getattr(read.fleet, "aged", read.fleet)
    doc, area = management_screen.document(read.connection, now=read.now, fleet=fleet, jobs=read.jobs, services=read.services), placer(read.connection)
    for repo in doc.get("repos") or []:
        repo["area"] = area(repo=repo.get("path"))  # the rail's Area pick (sd:15772)
    return doc


def _research(read):
    from ... import reports_screen

    return reports_screen.view("research")


def _land_preview(read):
    from ... import land

    return land.preview(read.connection, read.parameters)


def _land(payload, principal):
    from ... import land

    return land.request(payload)


def _standard_preview(read):
    from ... import standard

    return standard.preview(read.connection, read.parameters)


def _standard(payload, principal):
    from ... import standard

    return standard.request(payload)


def _end_session(payload, principal):
    from ... import claude_sessions

    return claude_sessions.end(payload)


PAGE = Page(
    section="Machines",
    routes=("/machines",),
    html="machines.html",
    item="sd:15977",
    api=(Api("/api/health", _read), Api("/api/health/toolbox", _toolbox), Api(pattern=r"/api/health/[a-z]+", example="/api/health/summary", read=_part, query=True),
         Api("/api/health/cleanup", write=_cleanup),
         Api("/api/management", _management),
         # Research (pack sd:7527): Resources > Research as the Repos filter, the sd-research-kit checkouts and documents.
         Api("/api/management/research", _research),
         # Land (sd:5104): the GET previews, the POST lands; `land` checks the preview's revision before anything moves.
         Api("/api/repos/land/preview", read=_land_preview, query=True), Api("/api/repos/land", write=_land),
         # Standard setup (sd:5610): the GET previews `sd fleet standard`, the POST applies the plan with its digest.
         Api("/api/repos/standard/preview", read=_standard_preview, query=True),
         Api("/api/repos/standard", write=_standard),
         # End session (sd:5126): SIGTERM to a Claude session on this Mac, once claude agents and ps still name its pid.
         Api("/api/claude-sessions/end", write=_end_session)),
    count="/api/health/summary",
)
