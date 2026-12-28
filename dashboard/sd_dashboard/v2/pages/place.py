"""Places (sd:5663): a realm with a report family of its own id is a place page, at /places?realm=<id>: an Overview of the
realm's tiles (`place_tiles`, sd:6162, sd:6164), whose buttons post /api/place/tiles, and links to the core pages that list
its rows (sd:15783). A plugin's area page reads its Tasks, Briefs and Reports here (`places`). The realm and family lines are the operator's, so no realm is named
here: place.js reads the id from the address and the label from /ui/sections.js, and the rail lists each realm place
(`places.realm_places`). Each view reads /api/place/<id>/<view>; an id that is not a realm id is a 404."""

from __future__ import annotations

from . import Api, Page

#: A realm id (`places.REALM_ID`).
ID = r"[a-z0-9][a-z0-9-]*"


def view(kind: str) -> Api:
    def read(read):
        from ... import places

        realm = read.path.split("/")[3]
        if realm in places.RESERVED and realm != "personal":  # Personal is a place of its own (sd:15772)
            return 404, {"error": f"{realm} is not a realm id"}
        if kind == "overview":
            from ... import place_tiles

            return place_tiles.document(realm, now=read.now, connection=read.connection)
        # A Reports row's Details read the jobs as the Reports page does (sd:5636).
        return getattr(places, kind)(read.connection, realm, now=read.now, **({"jobs": read.jobs} if kind == "reports" else {}))

    return Api(read=read, pattern=rf"/api/place/{ID}/{kind}", example=f"/api/place/acme/{kind}")


def _run(payload, principal):
    from ... import place_tiles

    return place_tiles.run(payload)


PAGE = Page(
    section="Places",
    routes=("/places",),
    html="place.html",
    item="sd:5663",
    api=(*(view(kind) for kind in ("overview", "tasks", "briefs", "reports")), Api("/api/place/tiles", write=_run)),
)
