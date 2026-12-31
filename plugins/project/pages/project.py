"""Experiments (sd:4639): a task's designation for the team experiments database. The part has no page: Tasks draws its
field in Details, and does not while it is off.

A built-in plugin since sd:16364. `sd_db.projection` stays in the library, as the drain in the research plugin reads it.
Off, `sd task edit --experiment` refuses, and a designation and the row a drain recorded stay on the item."""

from __future__ import annotations

import re

from sd_dashboard.v2.pages import Api, Page

DESIGNATE = r"/api/project/items/([1-9][0-9]{0,18})/experiment"


def _designate(payload, post):
    from sd_dashboard.routes import NotFound

    values, match = dict(payload), re.fullmatch(DESIGNATE, post.path)
    if match is None or int(match[1]) > 9223372036854775807:
        raise NotFound(post.path)
    revision, specs = values.pop("revision", None), values.get("experiment")
    if not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{64}", revision):
        raise ValueError("The current item revision is required. Reload the item.")
    # The values `sd task edit <n> --experiment` takes, to the same `projection.designate` (pack sd:3982).
    if set(values) != {"experiment"} or not isinstance(specs, list) or not 1 <= len(specs) <= 2 \
            or not all(isinstance(spec, str) for spec in specs):
        raise ValueError("Provide the experiment values: yes, of:M or off, and row:ID or new.")
    try:
        import sd_db.projection as projection
    except ImportError:
        raise ValueError("This sd_db has no projection; update the command pack.") from None
    return lambda connection: projection.designate(connection, int(match[1]), specs, who="dashboard",
                                                   expected_revision=revision)


PAGE = Page(
    section="Experiments", routes=(), html="", item="sd:16364",
    api=(Api(pattern=DESIGNATE, example="/api/project/items/1/experiment", write=_designate, post=True),),
)
