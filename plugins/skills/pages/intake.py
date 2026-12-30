"""Skills (sd:2123; Intake from sd:13303 until sd:15772): the pack catalog with each skill's weekly use. Review, Promote and Demote post
/api/skills/request, which files an item in Tasks. Re-import and Evaluate post /api/skills/intake, which runs `sd skill intake` and nothing
else (sd:3992). The Sources view reads the tracked skill repositories, and the Watched view the watch
entries beside them, at /api/skills/intake/repos and changes them at
/api/skills/intake/tracking, through the same verb (system sd:5478). The Usage view (sd:5881, Metrics' Skills view
until then) reads /api/skills/usage. The old screen, kept under /classic/, was retired in sd:3402.

A built-in plugin since sd:16356. `sd_dashboard.skills_screen` and `sd_dashboard.skill_intake` stay in the core, as its other
screens do; nothing there but this page reaches them. The `sd skill` verbs are the pack's and answer with this page off."""

from __future__ import annotations

from sd_dashboard.command_journal import Command, key
from sd_dashboard.v2.pages import Api, Page


def _read(read):
    from sd_dashboard import skills_screen
    from sd_db import workflow

    try:
        return skills_screen.document(read.connection, now=read.now)
    except (workflow.WorkflowError, OSError, ValueError) as problem:
        return 503, {"error": str(problem) or "the skill catalog could not be read"}


def _usage(read):
    import sqlite3

    from sd_dashboard import skills_screen
    from sd_db.errors import SdDbError

    try:
        return skills_screen.usage(read.connection, now=read.now)
    except (SdDbError, sqlite3.Error, ValueError) as problem:
        return 503, {"error": str(problem) or "skill use could not be read"}


def _intake(payload, principal):
    from sd_dashboard import skill_intake

    return skill_intake.intake(payload)


def _repos(read):
    from sd_dashboard import skill_intake

    return skill_intake.repos()


def _tracking(payload, principal):
    from sd_dashboard import skill_intake

    return skill_intake.tracking(payload)


def _request(payload, principal):
    from sd_db import skills_catalog

    if not {"skill", "action", "revision"} <= set(payload) <= {"skill", "action", "revision", "path_name"}:
        raise ValueError("Provide the skill, the action, its current revision and an optional workflow path.")
    if not all(isinstance(payload.get(name, ""), str) for name in ("skill", "action", "path_name")):
        raise ValueError("The skill, the action and the workflow path are names.")
    return lambda connection: skills_catalog.request(connection, payload["skill"], payload["action"],
        expected_revision=payload["revision"], path_name=payload.get("path_name"), who="dashboard")


PAGE = Page(
    section="Skills",
    # Operator 2026-12-24 (sd:15772): the page is Skills again, at /skills, in the rail's Knowledge group. /intake is no
    # route: old addresses get no redirect (operator 2026-12-25).
    routes=("/skills",),
    html="intake.html",
    item="sd:2123",
    api=(Api("/api/skills", _read), Api("/api/skills/intake", write=_intake),
         Api("/api/skills/intake/repos", _repos), Api("/api/skills/intake/tracking", write=_tracking),
         Api("/api/skills/usage", _usage), Api("/api/skills/request", write=_request)),
    commands=(Command(r"/api/skills/intake", "Skill intake", key("source", "scope")),
              Command(r"/api/skills/intake/tracking", "Skill tracking", key("action", "url"))),
    count="/api/skills",
    live=True,
)
