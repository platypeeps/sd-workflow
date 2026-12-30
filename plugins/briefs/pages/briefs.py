"""Briefs (sd:2112): the routine briefs the workflow database holds (sd:3459), each read on its item page. An adversarial
review's brief lists its recommendations from `/api/briefs/<item>/recommendations` and rules each at `/api/briefs/rule` (sd:5064, `review_screen`). Publish to
posts /api/briefs/publish, its untick /api/briefs/unpublish (sd:5489), and Publish now /api/briefs/publish-now, whose run is read at /api/briefs/publish-now/<id> (sd:5102). Mark read posts
/api/briefs/read, and the rail badge counts the new briefs of the last 7 days (sd:11229, sd:16435). Topics is this page's second document, at /briefs/topics
(sd:15977): Briefs opens it, and the rail lists no entry for it.

A built-in plugin since sd:16354. `sd_dashboard.briefs_screen` stays in the core, as Today and the area pages read it.
The Topics controls post the writing plugin's `<prefix>.topic.*` Run actions, which the read names (sd:16366)."""

from __future__ import annotations

from sd_dashboard.briefs_screen import READ_BYTES
from sd_dashboard.command_journal import Command
from sd_dashboard.v2.pages import Api, Page

RECOMMENDATIONS = r"/api/briefs/([1-9][0-9]{0,18})/recommendations"


def _read(read):
    from sd_dashboard import briefs_screen, v2
    from sd_dashboard.places import placer, series_job

    doc, area = briefs_screen.document(read.connection, now=read.now), placer(read.connection)
    for brief in doc["briefs"]:
        brief["area"] = area(repo=brief.pop("repo"), job=series_job(brief["series"]))
    doc["topics"]["actions"] = {verb: v2.run_action(f"topic.{verb}") for verb in ("add", "remove", "restore", "delete")}
    return doc


def _recommendations(read):
    import re

    from sd_dashboard import review_screen

    item = int(re.fullmatch(RECOMMENDATIONS, read.path)[1])
    if item > review_screen.MAX_ID:
        return 404, {"error": "No such brief."}
    return review_screen.recommendations(read.connection, item)


def _rule(payload, principal):
    from sd_dashboard import review_screen

    return review_screen.rule_request(payload)


def _publish(payload, principal):
    from sd_dashboard import publishing

    return publishing.brief_request(payload)


def _unpublish(payload, principal):
    from sd_dashboard import publishing

    return publishing.brief_unrequest(payload)


def _mark_read(payload, principal):
    from sd_dashboard import briefs_screen

    return briefs_screen.read_request(payload)


def _drain(payload, principal):
    from sd_dashboard import publish_drain

    return publish_drain.brief_request(payload)


def _drain_status(read):
    from sd_dashboard import publish_drain

    return publish_drain.status(read.path.rsplit("/", 1)[1])


PAGE = Page(
    section="Briefs",
    routes=("/briefs",),
    html="briefs.html",
    item="sd:2112",
    count="/api/briefs",
    more=((r"/briefs/topics", "topics.html"),),
    api=(Api("/api/briefs", _read),
         Api(pattern=RECOMMENDATIONS, example="/api/briefs/7/recommendations", read=_recommendations),
         Api("/api/briefs/rule", write=_rule),
         Api("/api/briefs/publish", write=_publish), Api("/api/briefs/unpublish", write=_unpublish),
         Api("/api/briefs/publish-now", write=_drain), Api("/api/briefs/read", write=_mark_read, limit=READ_BYTES),
         Api(pattern=r"/api/briefs/publish-now/drain-[A-Za-z0-9._-]+",
             example="/api/briefs/publish-now/drain-x-20261018T000000Z", read=_drain_status)),
    commands=(Command(r"/api/briefs/publish-now", "Publish now", lambda match, payload: f"brief sd:{payload.get('item')}",
                      run="drain"),),
)
