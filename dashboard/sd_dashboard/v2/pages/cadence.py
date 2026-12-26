"""Brief Cadence (operator 2026-12-24, sd:15772): the Briefs page's cadence strip as its own rail entry, under Activity.

It is the Briefs page at `/briefs/cadence`: `briefs.js` shows the cadence view alone there, and reads `/api/briefs` as Briefs
does. An old `/briefs#view=cadence` link opens it."""

from __future__ import annotations

from . import Page

PAGE = Page(section="Brief Cadence", routes=("/briefs/cadence",), html="briefs.html", item="sd:15772")
