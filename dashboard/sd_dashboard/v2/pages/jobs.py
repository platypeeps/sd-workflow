"""Jobs (sd:15977): what runs on a schedule, and what it said. Three views, each a reader of its own: Schedules
(`/api/health/jobs`, `pages.machines`), Reports (sd:2121, `/api/reports`) and Cadence (`/api/briefs`, the Briefs plugin's).

Acknowledge and Retry post routes v1 posts too, so they stay in server.py's action_route, beside the reopen route
Acknowledge's Undo posts (sd:2395). `sd reports acknowledge --all-clean` stays a CLI verb only: a clean run files no report."""

from __future__ import annotations

from . import Api, Page


def _read(read):
    from ... import reports_screen
    from ...places import placer, report_area

    doc, area = reports_screen.document(read.connection, now=read.now, jobs=read.jobs), placer(read.connection)
    for report in doc["reports"] or []:
        report["area"] = report_area(area, report["job"], report["basis"])
    return doc


PAGE = Page(
    section="Jobs",
    routes=("/jobs",),
    html="jobs.html",
    item="sd:15977",
    api=(Api("/api/reports", _read),),
    count="/api/reports",
)
