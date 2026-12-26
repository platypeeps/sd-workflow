"""Management (sd:2118): one reading of v1's repo table, fleet, runner, services and jobs reads. The classic Jobs and
Repos areas were retired in sd:3402; Services, Sessions and Protection stay as shared palette screens. The page reads
each job's log and cancels a running job, and filters and pages services (sd:3388); it has no pull and no gap matrix. Land (sd:5104) commits a checkout's work per item and enqueues it.
Standard setup (sd:5610) previews and applies the managed-repo standard.
End session (sd:5126) ends a Claude session on this Mac.
Machine (pack sd:7527) moved to Health > Machine (sd:11202), `/api/health/toolbox`.
Research is the Repos filter `?research=yes|no`, from `sd_tile.py research`."""

from __future__ import annotations

from . import Api, Page


def _read(read):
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
    section="Management",
    routes=("/management",),
    html="management.html",
    item="sd:2118",
    api=(Api("/api/management", _read),
         # Research (pack sd:7527): Resources > Research as the Repos filter, the sd-research-kit checkouts and documents.
         Api("/api/management/research", _research),
         # Land (sd:5104): the GET previews, the POST lands; `land` checks the preview's revision before anything moves.
         Api("/api/repos/land/preview", read=_land_preview, query=True), Api("/api/repos/land", write=_land),
         # Standard setup (sd:5610): the GET previews `sd fleet standard`, the POST applies the plan with its digest.
         Api("/api/repos/standard/preview", read=_standard_preview, query=True),
         Api("/api/repos/standard", write=_standard),
         # End session (sd:5126): SIGTERM to a Claude session on this Mac, once claude agents and ps still name its pid.
         Api("/api/claude-sessions/end", write=_end_session)),
    count="/api/management",
)
