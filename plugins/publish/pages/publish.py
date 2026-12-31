"""Publishing (sd:5102): Publish to, its untick (sd:5489) and Publish now, whose run is read by its id, for a research
document and for a routine brief. The part has no page: Documents, Briefs and the area pages draw its controls, and none
does while it is off (`SHELL_PARTS`).

A built-in plugin since sd:16364. `sd_dashboard.publishing` and `publish_drain` stay in the core, as other plugins read
them. Off, no page reads the queue, nothing queues a writing piece, and the `sd writing publication-*` verbs refuse; a
queued request and a claim in the journal stay as they are until the part is on again."""

from __future__ import annotations

from sd_dashboard import publish_drain, publishing
from sd_dashboard.command_journal import Command, key
from sd_dashboard.v2.pages import Api, Page

RUN = r"/publish-now/drain-[A-Za-z0-9._-]+"
EXAMPLE = "/publish-now/drain-x-20261018T000000Z"


def _status(read):
    return publish_drain.status(read.path.rsplit("/", 1)[1])


PAGE = Page(
    section="Publishing", routes=(), html="", item="sd:16364",
    commands=(
        Command(r"/api/publish/documents/publish-now", "Publish now", key("root", "file"), run="drain"),
        Command(r"/api/publish/briefs/publish-now", "Publish now", lambda match, payload: f"brief sd:{payload.get('item')}",
                run="drain"),
    ),
    api=(
        Api("/api/publish/documents/publish", write=lambda payload, principal: publishing.request(payload)),
        Api("/api/publish/documents/unpublish", write=lambda payload, principal: publishing.unrequest(payload)),
        Api("/api/publish/documents/publish-now", write=lambda payload, principal: publish_drain.request(payload)),
        Api(pattern=f"/api/publish/documents{RUN}", example=f"/api/publish/documents{EXAMPLE}", read=_status),
        Api("/api/publish/briefs/publish", write=lambda payload, principal: publishing.brief_request(payload)),
        Api("/api/publish/briefs/unpublish", write=lambda payload, principal: publishing.brief_unrequest(payload)),
        Api("/api/publish/briefs/publish-now", write=lambda payload, principal: publish_drain.brief_request(payload)),
        Api(pattern=f"/api/publish/briefs{RUN}", example=f"/api/publish/briefs{EXAMPLE}", read=_status),
    ),
)
