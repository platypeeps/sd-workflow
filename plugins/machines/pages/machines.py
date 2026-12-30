"""Machines (sd:15977): are the machines well? One page of four views, which were Health's and Management's until then.
Overview and Sessions read `/api/management`, one document the GitHub plugin's Repos page draws too. This machine and
Services read `/api/machines/<view>`, one view's areas, and `/api/machines/summary`, every area's lamp and the rail badge
without waiting on a walker; `/api/machines` is every area in one document. This machine draws `/api/machines/toolbox` too,
the other agents and drift.

Its writes: End session (sd:5126) ends a Claude session on this Mac, Refresh satellites (sd:5108) asks each other machine to
update, and Regenerate (sd:5405) signs a new upload link. Its service rows' Restart and Start post
`/api/services/<label>/<action>`, the route `sd services` shares (sd:3707), and its cleanups `/api/health/cleanup`.

A built-in plugin since sd:16361. What Jobs and the GitHub plugin's pages read as well stays in the core:
`sd_dashboard.v2.fleet_routes`, its screens, and the scripts `/ui/health.js` and `/ui/management.js`."""

from __future__ import annotations

from sd_dashboard.command_journal import Command, key
from sd_dashboard.v2.fleet_routes import part, seams
from sd_dashboard.v2.pages import Api, Page


def _read(read):
    from sd_dashboard import health_screen

    return health_screen.document(read.connection, now=read.now, release=read.release, **seams(read))


def _toolbox(read):
    """The tile Management > Machine drew (pack sd:7527), less its Containers heading and table (sd:11202) and its Cron
    jobs ones (sd:15783): the Containers area and Jobs > Schedules hold the same rows."""
    from sd_dashboard import reports_screen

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


def _end_session(payload, principal):
    from sd_dashboard import claude_sessions

    return claude_sessions.end(payload)


def _refresh_satellites(payload, principal):
    from sd_dashboard.management_screen import refresh_satellites

    # sd:5108: one request row every satellite answers on its next follow run; the post carries nothing.
    if payload:
        raise ValueError("Refresh satellites takes no values.")
    return refresh_satellites


def _regenerate_upload(payload, principal):
    from sd_dashboard import upload_link

    # sd:5405: sign a new upload link with local-shared-upload's signer and keep it as one setting row.
    if payload:
        raise ValueError("Regenerate takes no values.")
    return upload_link.regenerate


PAGE = Page(
    section="Machines",
    routes=("/machines",),
    html="machines.html",
    item="sd:15977",
    api=(Api("/api/machines", _read), Api("/api/machines/toolbox", _toolbox),
         Api(pattern=r"/api/machines/(summary|machine|status)", example="/api/machines/summary", read=part, query=True),
         # End session (sd:5126): SIGTERM to a Claude session on this Mac, once claude agents and ps still name its pid.
         Api("/api/machines/sessions/end", write=_end_session),
         Api("/api/machines/satellites/refresh", write=_refresh_satellites),
         Api("/api/machines/upload/regenerate", write=_regenerate_upload)),
    commands=(Command(r"/api/machines/sessions/end", "End session", key("id")),
              Command(r"/api/machines/upload/regenerate", "Regenerate upload link")),
    count="/api/machines/summary",
)
