"""Machines (sd:15977): are the machines well? One page of four views, which were Health's and Management's until then.
Overview and Sessions read `/api/management`: one reading of v1's repo table, fleet, runner, services and jobs reads, which
the GitHub plugin's Repos page draws too. This machine and Services read `/api/health/<view>`, one view's areas, and
`/api/health/summary`, every area's lamp and the rail badge without waiting on a walker; `/api/health` is every area in one
document. Jobs' Schedules and the plugin's Checkouts read `/api/health/<view>` as well, so each API keeps the name its data
had (docs/plugins.md, the core scripts a plugin loads).

Health's writes: its cleanups post /api/health/cleanup (sd:3393), which `health_cleanup` checks against the row's revision
before it prunes, deletes or removes anything; its service rows' Restart and Start post `/api/services/<label>/<action>`,
the route `sd services` shares (sd:3707). The page writes no vault note (sd:5134), and its vault mirror rows are gone
(sd:11255). This machine draws `/api/health/toolbox` too, the other agents and drift (`sd_tile.py toolbox`), less its
Containers table (the Containers area has those, richer) and its Cron jobs table (sd:15783: Schedules lists those jobs).
Schedules' document carries `schedules` too, the launchd calendar jobs, or the reason they were not read. Protection and
Security are the GitHub page's (`health_screen.GITHUB`).

Management's writes: Land (sd:5104) commits a checkout's work per item and enqueues it. Standard setup (sd:5610) previews
and applies the managed-repo standard. End session (sd:5126) ends a Claude session on this Mac. Research is the Repos
filter `?research=yes|no`, from `sd_tile.py research`."""

from __future__ import annotations

import re
import sqlite3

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
    views = [view for view, *_ in health_screen.VIEWS]
    if name not in views and name != "summary":
        return 404, {"error": f"Health has no view {name!r}: it has summary, {', '.join(views)}."}
    # sd:9757: the Machine view takes one `host`, another machine's stored reading; no other read takes a query.
    host = asked.get("host", [""])
    if (set(asked) - ({"host"} if name == "machine" else set()) or len(host) != 1
            or (host[0] and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", host[0]))):
        return 400, {"error": "This machine takes one host, a short host name; no other read takes a query."}
    if name == "summary":
        return health_screen.summary(read.connection, now=read.now, **_seams(read))
    # The schedules are read before the view gives its read slot back: they read the database (sd:11304).
    schedules = _schedules(read) if name == "jobs" else None
    # A view gives its read slot back before it waits on a walker (sd:7898); the summary waits on none.
    out = health_screen.part(read.connection, name, now=read.now, release=read.release, host=host[0] or None,
                             **_seams(read))
    return out if schedules is None or not isinstance(out, dict) else {**out, "schedules": schedules}


def _schedules(read) -> dict:
    from sd_db import operations

    return schedules(read.connection, read.jobs or operations.LaunchdBackend(), read.now)


def schedules(connection, backend, now: str) -> dict:
    """The launchd calendar jobs, as Management > Schedules read them until sd:11304, and each job's runs over the last
    seven local days, as Reports' run cadence table drew them; each read that failed says why."""
    from ... import management_screen, reports_screen

    try:
        jobs = management_screen.scheduled_jobs(connection, backend)
    except management_screen.FAILURES as failure:
        return {"jobs": None, "error": str(failure) or "the jobs could not be read", "days": [], "cadence": None,
                "cadence_error": "the jobs were not read"}
    days = reports_screen.local_days(now)
    dirs = getattr(backend, "jobs_dirs", None)
    for job in jobs:
        if dirs is not None:
            job["routine"] = routine_of(connection, dirs, job.get("name") or "")
        job.update(stated(dirs or [], job.get("name") or "", days[-1]))
    try:
        cadence, why = reports_screen.cadence(jobs, getattr(backend, "logs_dir", None), days), ""
    except reports_screen.FAILURES as failure:
        cadence, why = None, str(failure) or "the job logs could not be read"
    return {"jobs": jobs, "error": "", "days": days, "cadence": cadence, "cadence_error": why}


#: How a job's prompt names its routine (sd:11887): "a scheduled run of the '<name>' routine", the line every
#: routine job's JOB_PROMPT carries. The name is a store title, as `sd store get sys.routine <name>` reads it.
ROUTINE_NAMED = re.compile(r"the '([a-z0-9][a-z0-9_-]{0,99})' routine")
#: How a job's command reads its routine, which wins over the intro: "sd store get sys.routine <name>". The name is the
#: whole shell word, any store title; the row lookup refuses a name it does not hold (lead review round 4).
ROUTINE_READ = re.compile(r"sd store get sys\.routine ([^\s'\"`;|&<>()\\]+)")
#: The prefix `records.edit_row` gives the note that keeps a replaced body (sd:11253).
OLD_BODY = re.compile(r"Old body, before the edit by (.+?):\n\n", re.DOTALL)
#: A job file is a few lines; a larger one is not read, as half of one would state half its settings.
JOB_FILE_BYTES = 64 * 1024


def job_text(dirs, name: str) -> str:
    """The text of the job file `cron-jobs.sh` runs, the first of `dirs` that holds `<name>.job`; ValueError with the
    reason for a file not found, not read or over JOB_FILE_BYTES."""
    from pathlib import Path

    path = next((Path(folder) / f"{name}.job" for folder in dirs if (Path(folder) / f"{name}.job").is_file()), None)
    if path is None:
        raise ValueError(f"no job file {name}.job in {', '.join(str(folder) for folder in dirs)}")
    try:
        with path.open("rb") as handle:
            found = handle.read(JOB_FILE_BYTES + 1)
    except OSError as failure:
        raise ValueError(f"the job file {path} could not be read: {failure.strerror or failure}") from failure
    if len(found) > JOB_FILE_BYTES:
        raise ValueError(f"the job file {path} is larger than {JOB_FILE_BYTES // 1024} KiB")
    return found.decode("utf-8", "replace")


def stated(dirs, name: str, today: str) -> dict:
    """What the job's file says (sd:16400): `about`, its comment lines as one, cut at 220 characters, `ai`, whether it runs
    an agent, and `facets` (job_facets.py). A file not read gives "", None and each facet as unknown with the reason."""
    from sd_db import job_file

    from ... import job_facets

    try:
        job = job_file.read(job_text(dirs, name))
    except ValueError as failure:
        return {"about": "", "ai": None, "facets": job_facets.unread(str(failure))}
    ai, facets = job_facets.facets(job, today)
    return {"about": job.about[:220], "ai": ai, "facets": facets}


def routine_of(connection, dirs, name: str) -> dict | None:
    """The sys.routine row a job's prompt names, for Schedules' routine panel (sd:11887), or None for a job whose
    prompt names no routine.

    The job's file is `job_text`'s. Its JOB_PROMPT line names the routine. A file not found or not read, or a named
    routine with no row, is `error` with the reason, never None: a failed read is no answer. The row carries its body as stored, its stage and revision, and `history`, each body
    an edit replaced (records.edit_row's Old body notes), newest first.
    """
    from sd_db import records
    from sd_db.reads import item_notes
    from sd_db.workflow import MissingItem, WorkflowError

    try:
        text = job_text(dirs, name)
    except ValueError as failure:
        return {"name": "", "error": str(failure)}
    prompt = next((line for line in text.splitlines() if line.startswith("JOB_PROMPT=")), "")
    found, reads = ROUTINE_NAMED.search(prompt), sorted(set(ROUTINE_READ.findall("\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#")))))
    # Only a command that reads the store runs a routine row; an intro alone may front a job that reads a file.
    if not reads:
        return None
    # The job runs the routine its command reads; the intro sentence only names it. Two names that disagree are no
    # answer: Edit would write a routine the job may not run (lead review round 3).
    named = sorted(set(reads) | ({found[1]} if found else set()))
    if len(named) > 1:
        return {"name": reads[0] if len(reads) == 1 else "",
                "error": f"the job names {', '.join(repr(name) for name in named)}: its prompt's intro and the routine its "
                         f"command reads must agree before Edit routine writes one"}
    routine = named[0]
    try:
        row = records.get_row(connection, kind="routine", title=routine)
        # Newest first; the library reads them (criterion 12: no SQL in the dashboard).
        notes = sorted((note for note in item_notes(connection, row["id"]) if note["kind"] == "comment"),
                       key=lambda note: note["id"], reverse=True)
    except MissingItem as failure:
        return {"name": routine, "error": f"{failure}: the job reads no row; add it with `sd store import sys.routine "
                                          f"<folder>` or `sd store add sys.routine {routine} --body-file <file>`"}
    except (WorkflowError, sqlite3.Error) as failure:
        # A read that failed says so: the row may well be there (lead review of sd:11887).
        return {"name": routine, "error": f"the routine could not be read: {failure}"}
    history = []
    for note in notes:
        head = OLD_BODY.match(note["body"])
        if head:
            history.append({"at": note["timestamp"], "who": head[1], "body": note["body"][head.end():]})
    return {"name": routine, "item": row["id"], "stage": row["stage"], "revision": row["revision"], "body": row["body"],
            "history": history, "error": ""}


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
