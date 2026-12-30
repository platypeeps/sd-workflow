"""Now: the fleet's loudest facts, ranked, at the top of Today (sd:719 step 6).

The pack dashboard's Now view, carried across last because it is the merge
of every source the earlier steps moved: the checkout fleet (Repos and
Sessions, step 5, read by `fleet.collect` as a budgeted child) and the pull
requests `sd shadow sync` keeps in `shadow` (Trackers, step 4, read through
`progress.tracker_items`). The ranking, the row text and the ids are the
pack's `dashboard/now.py` at 85c4fa1b, function for function, with the same
rank numbers; the one thing the pack left in the page, the `band`
function of the pack's `dashboard/app.js`, is `band` here, because the band is a name for a
server-side number and a test can hold a Python function to the pack's
thresholds where it cannot hold a script.

**The rows arrive by `/api/now`, not in Today's HTML.** Today is the front
door, and the fleet is eighty-one checkouts read by five `git` commands each
(1.1 s at load ~4 on 2026-09-16, 12 s at the budget, twice: one child per
area). Rendering the rows into the page would put that read in front of
every Today load and in front of every test that opens the page --
`BrowserSession.setUp` GETs `/` before each of its tests, and so do the
remote-access and disconnect suites. The pack answered the same problem with
a JSON endpoint and a twenty-second cache; this module keeps the endpoint
and drops the cache, since nothing here is stored. The page carries the
section, its heading, the sources a reader without JavaScript can open
instead, and a Refresh control; the script fetches the document once and on
demand and paints each row's `band` as the class it was told.

**A collector that goes dark is a row, never an empty list.** The design
(question 2) records this as the property the plugin loader had and the
native views gave up until this step: a child that exits non-zero, overruns
its budget, or returns an incomplete document, and a shadow read that
raises, each become a rank-0 row naming the collector and carrying the
reason, so a fleet nobody could read never looks like a fleet with nothing
to say.

**What the shadow row can and cannot say.** The pack ranked a pull request
on how long nobody had touched it, `updated_at` against `STALE_DAYS`. The
`shadow` table has no such column -- `shadow_sync.store` says which two of
the sync's ten keys it does not write, and `updated_at` is one -- so the
days here are since the sync first saw the pull request open, `first_seen`,
and the row says "first seen Nd ago" rather than "quiet Nd". That is age,
the measure the pack's docstring set aside; a column for the tracker's own
stamp is a change to the pack's `sd_db` and not this one. `needs_you` only, as the
pack read `needsYou` only: a pull request that is merely yours is not one
that is waiting on you.

**No dismiss, but a snooze.** The pack's rows carried an ack key and a
control that wrote to an ack store; the decision that made the pack's
dashboard read-only deleted that store (sd:719, note 1347). The ids keep
the pack's shapes so the comparison holds row for row, and a snooze
(sd:1896, `snooze`) keys on them: a snoozed row is in `snoozed` until its
time and back in `rows` after it. Nothing here writes.

**Failed scheduled jobs are the fourth source.** Four launchd cron jobs
failed on 2026-09-27 and Today said nothing, because the pack's Now never
read jobs. The read is `sd_db.operations.inventory`, the one the
Operations Jobs area renders, so the two agree on what `failed` means: a
non-zero last exit, or a signal the kernel sent for cause. Its backend is
the server's `operations_backend`, and the job's log time is the mtime of
`<logs_dir>/<job>.log`, the file `cron-jobs.sh` appends every run to.
A failed job ranks `FAILED`, above every other source's row and below a
dark collector, and carries the retry the Operations Jobs area sends:
`launchctl kickstart <service>`. `failed` follows the rule of `cron-jobs.sh
status` (sd:16072): launchd's record of the last run, which a pass recorded
since clears, a hand-run through `cron-jobs.sh run` too.

**A job that is not failed can still want you** (sd:2014). Operations lists
`interrupted`, `unknown` and `unloaded` jobs under attention beside `failed`,
and Now showed only `failed`. Each is a row at `ATTENTION`, the look band:
an interrupted run may not have finished and carries the same retry; an
unloaded job never runs until it is loaded again; an unknown one is a job
launchd could not describe. None is a failure on its own record, so none
outranks a failed job.

**A failed job says why it looks failed** (sd:1166, sd:2095). Its detail
ends with `job_failures.classify`'s label, from launchd's record and the last
run's log, and the row carries it as `triage`. The label is advisory: the
rank, the order and the retry are what they were. Jev is asked the same
question in shadow and its answer is recorded, never shown (`job_failures`).
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from sd_db import operations, progress, reads, repos
from sd_db.errors import SdDbError
from sd_db.lane_rows import WAITS_ON_PR, lane_read_once

from . import (
    active_sessions,
    activity_screen,
    job_failures,
    pack_module,
    snooze,
    today_reports,
)
from . import fleet as fleet_module
from .operations_screen import _signal_name

__all__ = ["band", "document"]

# Ranks, not severities. 0 is loudest, and the band is derived from the
# number alone -- `kind` is a category and never a severity (the pack's
# R11-D20). The numbers are the pack's; `tests/test_now_screen.py` holds
# them to a copy taken by hand from `dashboard/now.py` at 85c4fa1b.
DARK = 0
# A scheduled job whose last run failed: not in the pack, which read no jobs.
# It sits in the loudest band with the dark rows, and after them.
FAILED = 1
# A job Operations lists under attention that did not fail: interrupted,
# unloaded or unknown (sd:2014). The look band, with the stale pull requests.
ATTENTION = 2
#: The job states Now raises a row for; Operations' "Jobs needing attention" holds the same four.
JOB_STATES = ("failed", "interrupted", "unknown", "unloaded")
AHEAD = 3
DIRTY = 4
# A pull request nobody has looked at for a fortnight, and one that is simply
# open. `FRESH` shares rank 4 with `DIRTY` deliberately: both are reminders
# rather than problems, and the two tie into one band. Ties break on `id`.
STALE = 2
FRESH = 4
STALE_DAYS = 14
# One row for every abandoned worktree, not one row each.
ABANDONED = 3
# A pinned checkout behind its origin (sd:3539): on the hub, a merged fix that
# is not live until a refresh. Not in the pack; the look band, with AHEAD.
PINNED = 3
#: What moves a pinned checkout, named in its row.
REFRESH = "local-repo-sync/repo-sync.sh refresh"
#: Needs you's quiet rows (sd:5921): new briefs and items in progress with no session, the queued band.
QUIET = 5
#: A past-due member this many days late, and not recurring, breaks out of its group as its own row (sd:5921).
LATE_DAYS = 30
#: Members a group row shows when opened; the rest are "N more" (sd:5921).
GROUP_SHOWN = 5
#: Each source's lamp on Today (sd:5921): the abandoned worktrees are checkouts, so they light Repos.
LAMP = {"repos": "repos", "sessions": "repos", "prs": "pulls", "jobs": "jobs", "lane": "lane",
        "reports": "reports", "mail": "mail", "gate": "gate", "live": "sessions"}

#: The three bands, loudest first; the script paints each as a class name.
BANDS = ("broken", "look", "queued")

#: The four sources, in the order the document reads them. Each names an
#: Operations area a reader can open when the script is off.
SOURCES = ("repos", "sessions", "prs", "jobs")


def band(rank: int) -> str:
    """The pack's `dashboard/app.js` `band` at 85c4fa1b: <= 1 broken, <= 3 look, else queued."""
    if rank <= 1:
        return "broken"
    if rank <= 3:
        return "look"
    return "queued"


def plural(count: int, one: str, many: str) -> str:
    return one if count == 1 else many


def backbone_rows(repos: list[dict]) -> list[dict]:
    """The fleet's own half of Now, from `fleet.collect("repos")["repos"]`.

    Ahead and dirty are one row, not two: a repo with unpushed commits and a
    dirty tree has one thing wrong with it, and the branch that says so is
    the more urgent of the pair. A checkout the child could not read has no
    counts (`dirty` and `ahead` are None) and raises no row here: the Repos
    area says why, row by row, and Now says when the whole collector is dark.
    """
    out: list[dict] = []
    for repo in repos:
        name, branch = repo["name"], repo.get("branch") or "?"
        ahead, dirty = repo.get("ahead") or 0, repo.get("dirty") or 0
        # pin_state's "pinned at <sha>, N behind origin/<default>" (sd:3539),
        # beside whatever else the checkout says; an unread count raises none.
        behind = repo.get("pinned_behind") or 0
        if behind:
            target = f"origin/{repo.get('default') or '?'}"
            out.append({
                "rank": PINNED,
                "kind": "pinned",
                "id": f"pinned:{name}:{behind}",
                "what": f"{name} pinned {behind} behind {target}",
                "detail": f"merged commits on {target} are not live here until the next refresh",
                "cli": REFRESH,
                "source": "repos",
            })
        if ahead:
            out.append({
                "rank": AHEAD,
                "kind": "ahead",
                "id": f"ahead:{name}:{ahead}",
                "what": f"{name} has {ahead} unpushed {plural(ahead, 'commit', 'commits')}",
                "detail": f"{branch} · "
                          + (f"{dirty} dirty {plural(dirty, 'file', 'files')}" if dirty else "clean tree"),
                "source": "repos",
            })
        elif dirty:
            out.append({
                "rank": DIRTY,
                "kind": "dirty",
                "id": f"dirty:{name}:{dirty}",
                "what": f"{name} has {dirty} uncommitted {plural(dirty, 'file', 'files')}",
                "detail": f"{branch} · last commit {repo.get('last') or '?'}",
                "source": "repos",
            })
    return out


def stale_days(stamp: str, today: str) -> int | None:
    """Whole days between two `YYYY-MM-DD` prefixes, or None if either is unusable.

    Compared as dates rather than parsed as timestamps, as the pack did: the
    column holds whatever the sync wrote, and a row with a malformed stamp
    must still render -- it just cannot be ranked by one.
    """
    try:
        was = date.fromisoformat(stamp[:10])
        now = date.fromisoformat(today[:10])
    except (TypeError, ValueError):
        return None
    return (now - was).days


def pr_rows(rows: list[dict], today: str) -> list[dict]:
    """Open pull requests that are waiting on you, loudest when quiet.

    `rows` are `progress.tracker_items(connection, tracker="github")`'s;
    the `pull` rows carrying `needs_you` are the ones the contributions
    projection says are waiting on the operator. The rank is in the id
    deliberately, as the pack's was: every other id keys on the fact that
    changed, and a pull request's condition -- fresh or stale -- is the fact.
    """
    out = []
    for row in rows:
        if (row.get("kind") or "") != "pull" or not row.get("needs_you"):
            continue
        days = stale_days(row.get("first_seen") or "", today)
        quiet = days is not None and days >= STALE_DAYS
        rank = STALE if quiet else FRESH
        out.append({
            "rank": rank,
            "kind": "pr",
            "id": f"pr:{row.get('repo')}#{row.get('number')}:{rank}",
            "what": f"{row.get('repo')}#{row.get('number')} open"
                    + (f", first seen {days}d ago" if quiet else ""),
            "detail": row.get("title") or "",
            "source": "prs",
            # A snooze's problem (sd:1896): the days since first seen drift each day; the rank is in the id.
            "problem": [f"{row.get('repo')}#{row.get('number')}", row.get("title") or ""],
        })
    return out


def session_rows(trees: list[dict]) -> list[dict]:
    """Worktrees the fleet has registered whose directories are gone, as one row.

    Keyed on the count, like the repository rows and for the same reason: an
    ack of the eight that were dismissed should not cover whatever number
    this grows to next week.
    """
    count = sum(1 for tree in trees if not tree.get("live"))
    if not count:
        return []
    return [{
        "rank": ABANDONED,
        "kind": "worktree",
        "id": f"worktrees:{count}",
        "what": f"{count} abandoned {plural(count, 'worktree', 'worktrees')}",
        "detail": "worktrees whose folders are gone",
        "cli": "git worktree prune",
        "source": "sessions",
    }]


def _log_time(log: Path | None) -> str:
    if log is None:
        return "log unknown"
    try:
        return "log " + datetime.fromtimestamp(log.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    except FileNotFoundError:
        return "no log file"
    except OSError:
        return "log unreadable"


def _log_at(log: Path | None) -> str | None:
    """The log's last write as UTC ISO, the time the day track marks a failed run at; None when it cannot be read."""
    try:
        return _utc(log.stat().st_mtime) if log is not None else None
    except OSError:
        return None


def _utc(when) -> str | None:
    """A time as `YYYY-MM-DDTHH:MM:SSZ`: an epoch, or ISO text, a naive one read as UTC. None when it is not a time."""
    try:
        at = (datetime.fromtimestamp(when, timezone.utc) if isinstance(when, (int, float))
              else datetime.fromisoformat(str(when).replace(" ", "T").replace("Z", "+00:00")))
    except (TypeError, ValueError, OSError):
        return None
    return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def job_rows(jobs: list[dict], logs_dir: Path | None) -> list[dict]:
    """One row for each job `operations.inventory` reads as needing attention.

    The id keys on the outcome, the signal when launchd names one and the
    exit code otherwise, as the other ids key on the fact that changed. The
    log time is when the last run wrote its log; a job with no log file, an
    unreadable one, or a backend with no `logs_dir` says so rather than
    guess, and still gets its row. The retry line is in `retry`, which
    Details shows and a script acts on; the detail is one plain line, and a
    row's other command is its `cli`, also for Details (sd:9316). Only a
    failed or interrupted job has one: Operations refuses retry for the rest.
    `state` is the job's own, for a page that words the rows by it. A
    failed job also carries `triage`, `job_failures.classify`'s label, at the
    end of its detail; it changes neither the rank nor the retry. Its `run`
    is the job's, launchd's last run, so Jev's shadow asks once per run and
    not once per outcome (sd:2904). A row with a retry also carries what
    Today's Retry posts and reads (sd:3386): the job's `revision`, which
    `operations.retry_job` checks, so a job that changed since the read is
    refused; its retry `capability`; and its last `exit`, as Retry asks
    first after 127 (sd:3392).
    """
    out = []
    for job in jobs:
        state = job.get("state")
        if state not in JOB_STATES:
            continue
        name, code, killed = job["name"], job.get("last_exit"), job.get("last_signal")
        service = job.get("service")
        row = {"rank": FAILED if state == "failed" else ATTENTION, "kind": "job", "state": state, "source": "jobs",
               "service": service}
        log = None if logs_dir is None else logs_dir / f"{name}.log"
        if state in ("failed", "interrupted"):
            logged = _log_time(log)
            retry = f"launchctl kickstart {service}" if service else "press Retry: launchd names no service"
            row.update(detail=logged, retry=retry, job=name, exit=code, at=_log_at(log),
                       revision=job.get("revision"), capability=(job.get("capabilities") or {}).get("retry"))
        if state == "failed":
            # launchd can report `last exit code = 0` beside a terminating signal;
            # the signal is the cause, so it names the row.
            outcome = _signal_name(killed) if killed is not None else f"exit {code}" if code is not None else "no exit code"
            triage = job_failures.classify(job, log)
            row.update(id=f"job:{name}:{f'signal{killed}' if killed is not None else code}", what=f"{name} failed with {outcome}",
                       job=name, run=job.get("run"), triage=triage, detail=f"{row['detail']} · triage: {triage['class']}, {triage['why']}")
            # A snooze's problem (sd:1896) is the outcome: each run's log time moves the detail.
            row["problem"] = [row["what"]]
        elif state == "interrupted":
            stop = _signal_name(killed) if killed is not None else "a stop with no signal recorded"
            row.update(id=f"job:{name}:interrupted{killed if killed is not None else ''}",
                       what=f"{name} was interrupted by {stop}")
            row["problem"] = [row["what"]]
        elif state == "unloaded":
            row.update(id=f"job:{name}:unloaded", what=f"{name} is installed but not loaded",
                       detail="launchd will not run it until it is loaded", cli=f"local-cron-jobs/cron-jobs.sh install {name}")
        else:
            # The inventory carries no observation reason; Jobs shows it, and launchctl prints the record.
            check = f"launchctl print {service}" if service else "launchctl print <service>"
            row.update(id=f"job:{name}:unknown", what=f"{name}: launchd state unknown",
                       detail="launchctl gave no state the dashboard recognises", cli=check)
        out.append(row)
    return out


#: The most slots a day a job draws on the day dial; one that runs more often, hourly say, is a row with its count and
#: no mark: nine hourly jobs are 216 marks a day, and the band then shows nothing else.
DAY_SLOTS = 12


def jobs_day(jobs: list[dict], now: str, error: str = "", rows: list[dict] | None = None) -> dict:
    """`{rows, error}` for Today's day dial (pack sd:15867): each job with a calendar slot, from the inventory the read
    already holds, so this asks launchd and the database nothing.

    A row is `{name, state, last_exit, last_signal, why, slots, per_day}`. `why` is the detail of the job's row in `rows`
    (`job_rows`), its log time and triage, so the dial's hover says what Needs you says (sd:16092); "" for a job with none. `slots` are the instants its calendar names on
    the machine's day before, day of and day after `now`, as launchd reads them: in the machine's zone, a missing key
    being every value. The page keeps the ones on its own day in the display zone. `per_day` is how many the machine's
    day of `now` holds; a job with more than `DAY_SLOTS` of them carries none, and the page counts a row with no
    slot as one that runs too often. Each other day with more than `DAY_SLOTS` gives none of its own. So a job with
    no slot left on the three days has no row. The result is the job's last one: launchd keeps no result per slot.
    `error` is why the jobs were not read; the page then draws the band as not read, never as a day with no job.
    """
    if error:
        return {"rows": [], "error": error}
    today = datetime.fromisoformat(now.replace("Z", "+00:00")).astimezone().date()
    why = {row["job"]: row["detail"] for row in rows or [] if row.get("kind") == "job" and row.get("job")}
    found_rows = []
    for job in jobs:
        slots: dict = {today + timedelta(days=offset): set() for offset in (-1, 0, 1)}
        for entry in job.get("schedule") or []:
            hours = [entry["Hour"]] if "Hour" in entry else range(24)
            minutes = [entry["Minute"]] if "Minute" in entry else range(60)
            for day, found in slots.items():
                # launchd counts Sunday as 0 and as 7; a day the month lacks has no slot.
                if (entry.get("Month", day.month) != day.month or entry.get("Day", day.day) != day.day
                        or entry.get("Weekday", day.isoweekday()) % 7 != day.isoweekday() % 7):
                    continue
                for hour in hours:
                    for minute in minutes:
                        try:
                            at = datetime(day.year, day.month, day.day, hour, minute).astimezone(timezone.utc)
                        except ValueError:
                            continue
                        found.add(at.strftime("%Y-%m-%dT%H:%M:%SZ"))
        # The day's own slots are counted (closing review, sd:15862): counted over every entry, two times a day listed
        # for each weekday were 14, and the job lost both marks. A job with no slot on the three days has no row.
        # A day past `DAY_SLOTS` gives none (second review, sd:15862): read on a Saturday, a Monday to Friday hourly job
        # sent Friday's 24 slots. With today past it the row has no slot; with no slot left there is no row.
        per_day = len(slots[today])
        kept = sorted(set().union(*(found for found in slots.values() if len(found) <= DAY_SLOTS)))
        if kept or per_day > DAY_SLOTS:
            found_rows.append({"name": job["name"], "state": job.get("state"), "last_exit": job.get("last_exit"),
                               "last_signal": job.get("last_signal"), "why": why.get(job["name"], ""), "per_day": per_day,
                               "slots": kept if per_day <= DAY_SLOTS else []})
    return {"rows": found_rows, "error": ""}


def dark_row(source: str, reason: str) -> dict:
    """The row a collector that went dark raises: rank 0, the collector, the reason."""
    return {
        "rank": DARK,
        "kind": "dark",
        "id": f"dark:{source}",
        "what": f"{source} could not be read",
        "detail": reason,
        "source": source,
    }


def unread_row(source: str, unread: dict[str, str]) -> dict:
    """A source read only in part (sd:5939): one dark row naming the parts not read, so its lamp reads unknown and the
    badge counts it, never a quiet 0."""
    names = sorted(unread)
    more = f" and {len(names) - 3} more" if len(names) > 3 else ""
    return {**dark_row(source, "; ".join(f"{name}: {unread[name]}" for name in names[:3]) + more),
            "what": f"{source} not read for {', '.join(names[:3])}{more}", "partial": True}


def unread_rows(sources: dict, kept: dict, queue: dict, active: dict, reported: dict, mail: dict) -> list[dict]:
    """The dark rows for every read that failed in part or that a document reports instead of raising (sd:5939): a lane
    Queue could not list, the gate, the reports, the mail, a checkout the fleet could not read and a live-session source.
    A collector that failed whole is already its own dark row and adds none here. Each branch first checks that its
    source was accepted, then reads only values of the shape it needs: a malformed part is skipped, never a raise."""
    def text(value, default=""):
        return value if isinstance(value, str) and value else default

    def listed(value):
        return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []

    rows = []
    if not sources["lane"] and isinstance(queue, dict):
        unread = {Path(p["repo"]).name: text(p.get("error"), "no reason given")
                  for p in listed(queue.get("problems")) if text(p.get("repo"))}
        if unread:
            rows.append(unread_row("lane", unread))
        gates = queue.get("gates")
        if isinstance(gates, dict) and text(gates.get("error")):
            rows.append(dark_row("gate", gates["error"]))
    if text(reported.get("problems_error")):
        rows.append(dark_row("reports", reported["problems_error"]))
    if text(mail.get("mail_error")):
        rows.append(dark_row("mail", mail["mail_error"]))
    else:
        unread = {u["repo"]: text(u.get("reason"), "no reason given") for u in listed(mail.get("mail_unread")) if text(u.get("repo"))}
        if unread:
            rows.append(unread_row("mail", unread))
    # Only a fleet document `_repos` accepted: its rows are dicts with a text name and a text or empty error.
    if not sources["repos"]:
        checkouts = {repo["name"]: repo["error"] for repo in kept["repos"]["repos"] if repo.get("error")}
        if checkouts:
            rows.append(unread_row("repos", checkouts))
    # The fleet's sessions document failing whole is already the dark sessions row.
    live = {name: why for name, why in (active.get("sources") or {}).items()
            if text(why) and not (name == "fleet" and sources["sessions"])} if isinstance(active.get("sources"), dict) else {}
    if text(active.get("error")):
        live["sessions"] = active["error"]
    if live:
        rows.append(unread_row("live", live))
    return rows


def merge(rows: list[dict]) -> list[dict]:
    """Every row there is, loudest first.

    Sorted on `(rank, id)` rather than on rank alone: rank ties are the common
    case, and a sort that leaves them in collection order reshuffles the list
    under the operator every time the fleet answers in a different order.
    """
    return sorted(rows, key=lambda row: (row.get("rank", 9), row.get("id", "")))


def _repos(fleet_read) -> list[dict]:
    document = fleet_read("repos")
    rows = document.get("repos") if isinstance(document, dict) else None
    if not isinstance(rows, list) or any(not isinstance(row, dict) or not isinstance(row.get("name"), str)
                                         or (row.get("ahead") is not None and type(row.get("ahead")) is not int)
                                         or (row.get("dirty") is not None and type(row.get("dirty")) is not int)
                                         or (row.get("pinned_behind") is not None
                                             and type(row.get("pinned_behind")) is not int)
                                         or not isinstance(row.get("error") or "", str)
                                         for row in rows):
        raise ValueError("fleet collector returned an incomplete repos document")
    return backbone_rows(rows)


def _sessions(fleet_read) -> list[dict]:
    document = fleet_read("sessions")
    trees = document.get("worktrees") if isinstance(document, dict) else None
    if not isinstance(trees, list) or any(not isinstance(tree, dict) or not isinstance(tree.get("live"), bool)
                                          for tree in trees):
        raise ValueError("fleet collector returned an incomplete sessions document")
    return session_rows(trees)


def _prs(connection, today: str) -> list[dict]:
    return pr_rows(progress.tracker_items(connection, tracker="github"), today)


def _jobs(connection, backend, listed: list | None = None) -> list[dict]:
    # `logs_dir` only places the log; a backend without one still lists jobs.
    jobs = operations.inventory(connection, backend=backend)["jobs"]
    if listed is not None:
        listed.extend(jobs)  # the day dial's slots, from this one inventory read (pack sd:15867)
    return job_rows(jobs, getattr(backend, "logs_dir", None))


def work_rows(connection: sqlite3.Connection, now: str) -> list[dict]:
    """The items `sd today` lists, in its order, as rows a snooze can hold (sd:3271).

    The id is `item:<id>`, so the key is `today:item:<id>`. The row's problem is its status and due date: a changed
    item is not the one the operator snoozed, and a new title is not a new problem. `item_kind` and `revision` are what
    Today's Fix reads and posts (sd:3456): the item's kind names the session, and the revision binds the click to this read.
    """
    from sd_db.today import LANDING, landing_ids

    rows = reads.today_items(connection, now=now)
    # One batched revision read for the list, not an `item_state` per row (sd:3531).
    revisions = reads.revisions(connection, [row["id"] for row in rows])
    # sd:11468: a blocked item a live lane entry holds reads landing; its snooze `problem` keeps the store's status.
    landing = landing_ids(connection, rows)

    def column(row, name):
        return row[name] if name in row.keys() else None

    def status(row):
        return LANDING if row["id"] in landing else row["status"]

    # `repo`, `priority` and `recurring` place the row in Needs you's groups (sd:5921); an older schema reads none.
    return [{"id": f"item:{row['id']}", "kind": "item", "item": row["id"], "what": f"#{row['id']} {row['title']}",
             "detail": f"{status(row)} · due {row['due']}" if row["due"] else status(row),
             "state": status(row), "due": row["due"], "problem": [row["status"], row["due"]],
             "item_kind": row["kind"], "revision": revisions[row["id"]],
             "repo": Path(column(row, "repo")).name if column(row, "repo") else "", "priority": column(row, "priority"),
             "recurring": bool(column(row, "recurrence")), "since": column(row, "status_since"),
             # sd:11216: who owes a followup, as Decide's Followups splits them (`tasks_screen.owed_by`).
             "owed_by": _owed_by(row),
             # sd:11218: a followup a run filed is Tasks' row, so Today lists it as work, not as one the operator owes.
             "machine": _machine(row)}
            for row in rows]


def _machine(row) -> bool:
    from .tasks_screen import machine_filed

    keys = row.keys()
    return machine_filed(row["source"] if "source" in keys else None,
                         row["external_id"] if "external_id" in keys else None)


def _owed_by(row) -> str | None:
    from .tasks_screen import owed_by as owed

    return owed(row) if "fields" in row.keys() else None


def lane_rows(lanes: list[dict]) -> list[dict]:
    """Each lane's blocked and tripped entries as Needs you rows (sd:5921, sd:14254): broken, and keyed on the head the
    entry ended at; one whose merge waits on its pull request asks for a look (sd:15119). A tripped one waits on the lead's split or Release in Queue, and carries its hold as `tripped`.

    The row carries what Queue's Retry and Approve post (`/api/queue/move`): the repo path, the item, the lane's
    revision and the full head, so Today's Retry acts on the entry the read showed and nothing newer; and, from a failed
    entry, whether its head is `unchanged` since and prepare's `failure`, which Retry names before it asks (pack sd:8584).
    """
    out = []
    for lane in lanes:
        for row in lane.get("rows") or []:
            if row.get("state") not in ("blocked", "tripped"):
                continue
            where = row.get("step") or row.get("status") or "the lane"
            tripped, waits = row["state"] == "tripped", bool(row.get("waits"))
            out.append({"rank": ATTENTION if waits else FAILED, "kind": "lane", "id": f"lane:{lane['repo']}:{row['item']}:{row.get('head') or ''}",
                        "what": f"{lane['repo']} sd:{row['item']} " + ("tripped the lane circuit breaker" if tripped else WAITS_ON_PR
                                                                       if waits else f"blocked at {where}"),
                        "detail": row.get("tripped") if tripped else
                        f"{row.get('who') or 'lane'}: {row.get('reason') or row.get('status')}",
                        "tripped": row.get("tripped"),
                        "source": "lane", "at": row.get("finished"), "item": row["item"], "title": row.get("title") or "",
                        "repo": lane["repo"], "repo_path": lane["path"], "repo_key": lane.get("key"),
                        "lane_revision": lane["revision"],
                        "head": row.get("head") or "", "expected_head": row.get("expected_head") or "",
                        "runner_merge": lane.get("runner_merge"),
                        "unchanged": row.get("unchanged"), "failure": row.get("failure") or {},
                        "held": row.get("held")})
    return out


def report_rows(problems: list[dict]) -> list[dict]:
    """The open problem reports as Needs you rows (sd:5921), in the look band; Fix and Acknowledge are each one's acts, and
    a report another session took names who has it (pack sd:7683). pack sd:7776: a pr-attention report's `pr_url` is its
    pull's address (`places.pull_url`), for the row's Open PR link; None on any other."""
    from .places import pull_url

    return [{**problem, "rank": ATTENTION, "kind": "report", "what": f"Report: {problem['title']}",
             "pr_url": pull_url(problem.get("job"), problem.get("basis")),
             "detail": " · ".join(part for part in (problem.get("why"), f"on {problem['host']}" if problem.get("host") else "",
                                                     f"repeats {problem['repeats']}×" if problem.get("repeats") else "",
                                                     problem.get("claim")) if part)
                       or "asks for a person",
             "source": "reports", "problem": [problem["title"], problem.get("why")]}
            for problem in problems]


def mail_rows(mail: list[dict]) -> list[dict]:
    """The mail threads waiting on the operator as Needs you rows (sd:5921), in the look band."""
    return [{**thread, "rank": ATTENTION, "kind": "mail", "id": f"mail:{thread['thread']}",
             "what": f"Mail: {thread['subject'] or '(no subject)'}",
             "detail": f"from {thread['who'] or 'someone'} to the {thread['repo']} alias", "source": "mail",
             "problem": [thread["thread"], thread["at"]]}
            for thread in mail]


def _group(group_id: str, what: str, detail: str, rank: int, members: list[dict], *, source: str = "",
           kind: str = "group") -> dict:
    return {"rank": rank, "kind": kind, "id": group_id, "what": what, "detail": detail, "source": source,
            "group": True, "members": members, "more": max(0, len(members) - GROUP_SHOWN),
            "at": min((member.get("at") or "" for member in members), default="") or None}


def _late_days(row: dict, today: str) -> int | None:
    days = stale_days(row.get("due") or "", today)
    return days if days is not None and days > 0 else None


def work_needs(work: list[dict], live: set[int], today: str) -> list[dict]:
    """The work items as Needs you rows (sd:5921): one group row per kind, so a list of 142 reads as a few.

    Ready to send, past due, and in progress with no live session each collapse into one group row once there are two;
    an item in progress with a session is a Queue view live row only, past due or not (sd:5954). A past-due member with priority 1,
    or one more than `LATE_DAYS` late that does not recur, breaks out as its own row, so a group never hides it. What is
    left, due today and not started, is one queued group.
    """
    ready, late, idle, due, alone = [], [], [], [], []
    # sd:11216: a followup is Decide's Followups' row, not Today's: the overdue ones the operator owes are one line
    # that links the tab, and none of them is a row here.
    # A followup a run filed (sd:11218) is Tasks' and stays a work row here, and with the Decide plugin off (sd:16357) so
    # does each one the operator owes.
    from . import v2

    tab = "Decide" in v2.SECTIONS
    owed = [row for row in work if tab and row.get("item_kind") == "followup" and not row.get("machine")
            and row.get("owed_by") is None and _late_days(row, today) is not None]
    work = [row for row in work if row.get("item_kind") != "followup" or row.get("machine")
            or not tab and row.get("owed_by") is None]
    for row in work:
        row = {**row, "source": "tasks", "at": row.get("since")}
        if row["state"] == "in_progress" and row["item"] in live:
            continue
        days = _late_days(row, today)
        if row["state"] == "ready_to_send":
            ready.append({**row, "rank": ATTENTION})
        elif days is not None:
            row = {**row, "rank": ATTENTION}
            (alone if row.get("priority") == 1 or (days > LATE_DAYS and not row.get("recurring")) else late).append(row)
        elif row["state"] == "in_progress":
            idle.append({**row, "rank": QUIET})
        else:
            due.append({**row, "rank": QUIET})

    def by_repo(rows):
        counts: dict[str, int] = {}
        for row in rows:
            counts[row.get("repo") or "no repo"] = counts.get(row.get("repo") or "no repo", 0) + 1
        return " · ".join(f"{repo} {count}" for repo, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))

    def oldest(rows):
        return min((row["due"] for row in rows if row.get("due")), default="")

    out = list(alone)
    if owed:
        out.append({"id": "followups", "kind": "triage", "rank": ATTENTION, "source": "tasks",
                    "what": f"{len(owed)} {'followup you owe is' if len(owed) == 1 else 'followups you owe are'} overdue",
                    "detail": f"I owe, overdue {len(owed)}",
                    "links": [{"label": "I owe, overdue", "n": len(owed), "href": "/decide?area=all#view=followups"}]})
    for group_id, rows, what, detail, rank in (
            ("group:ready", ready, f"{len(ready)} ready to send", f"finished, not sent · oldest #{ready[0]['item']}"
             if ready else "", ATTENTION),
            ("group:late", late, f"{len(late)} items past due", f"{by_repo(late)} · oldest due {oldest(late)}", ATTENTION),
            ("group:idle", idle, f"{len(idle)} in progress, no session", ", ".join(f"#{row['item']}" for row in idle[:4]),
             QUIET),
            ("group:due", due, f"{len(due)} due today", by_repo(due), QUIET)):
        if len(rows) == 1:
            out.append(rows[0])
        elif rows:
            out.append(_group(group_id, what, detail, rank, rows, source="tasks"))
    return out


def brief_needs(briefs: list[dict], today: str) -> list[dict]:
    """Today's new briefs as one line, "Briefs: N new today", one link per series to Briefs filtered to it (sd:11229).

    No line when no brief filed today is new; an older new brief waits on Briefs, never on Today.
    """
    fresh = [brief for brief in briefs if brief.get("new") and brief.get("day") == today]
    if not fresh:
        return []
    counts: dict[str, int] = {}
    for brief in fresh:
        counts[brief.get("src") or "brief"] = counts.get(brief.get("src") or "brief", 0) + 1
    return [{"id": "briefs", "kind": "triage", "rank": QUIET, "source": "briefs",
             "what": f"Briefs: {len(fresh)} new today", "detail": ", ".join(counts),
             "links": [{"label": src, "n": n, "href": f"/briefs?new=1&src={quote(src)}"}
                       for src, n in sorted(counts.items())]}]


def flaky_rows(connection: sqlite3.Connection, now: str) -> tuple[list[dict], int]:
    """Each flaky head of the last week as a look row on the Lane lamp (pack sd:7663; Metrics' Flaky tests until then),
    and the count of lane entries that could not be read (pack sd:7706).

    `metrics_screen.flaky` finds them: a head the gate failed at, then passed at that same head. Its problem is the
    repository, the head and the failures, so a snooze holds until the gate fails that head again.
    """
    from .metrics_screen import flaky

    heads, unreadable = flaky(connection, now)
    return [{"rank": ATTENTION, "kind": "flaky", "id": f"flaky:{found['repository']}:{found['head']}",
             "what": " ".join(part for part in ("Flaky:", found["repository"],
                                                 f"sd:{found['item']}" if found.get("item") else "",
                                                 f"at {found['head'][:12]}") if part),
             "detail": f"the gate failed {len(found['failed'])}× at this head, then passed at it",
             "source": "lane", "at": found["passed"], "item": found.get("item"), "title": found["title"],
             "repo": found["repository"], "head": found["head"], "failed": found["failed"], "passed": found["passed"],
             "status": found["status"], "runs": found["runs"], "pass_run": found["pass_run"],
             "problem": [found["repository"], found["head"], found["failed"]]}
            for found in heads], unreadable


def flaky_needs(rows: list[dict]) -> list[dict]:
    """The flaky heads (pack sd:7663): two or more fold into one look group row that opens to them, as the work groups
    do; a lone head is its own row."""
    if len(rows) < 2:
        return rows
    return [_group("group:flaky", f"{len(rows)} flaky heads", " · ".join(sorted({row["repo"] for row in rows})),
                   ATTENTION, rows, source="lane")]


def report_needs(rows: list[dict]) -> list[dict]:
    """The report rows (sd:14703): two or more open pr-attention reports fold into one look group row that opens to
    them, as the flaky heads do; a lone one, and every other report, is its own row. The headline and the repo totals
    count pulls, not reports: reports on one pull, its address in any case, are one pull; a report whose basis names
    no pull is one pull of no known repo."""
    from collections import Counter

    from sd_db.pr_attention import JOB

    from .places import PULL

    reports = [row for row in rows if row.get("job") == JOB]
    if len(reports) < 2:
        return rows
    # GitHub reads an owner and a repo name in any case, so one pull is one lower-cased address.
    pulls = {(row.get("pr_url") or "").lower() or row["id"] for row in reports}
    found = (PULL.fullmatch(pull) for pull in pulls)
    repos = Counter(f"{match[1]}/{match[2]}" for match in found if match)
    detail = " · ".join(f"{repo} {n}" for repo, n in sorted(repos.items(), key=lambda pair: (-pair[1], pair[0])))
    what = f"{len(pulls)} {plural(len(pulls), 'pull request needs', 'pull requests need')} attention"
    return [*(row for row in rows if row.get("job") != JOB),
            _group("group:pr-attention", what, detail, ATTENTION, reports, source="reports")]


def grill_rows(connection: sqlite3.Connection) -> list[dict]:
    """Each weekly grill the KISS audit filed with questions open, as one queued Needs you row (pack sd:6022).

    The operator starts it by saying 'grill' in a fresh session, which walks its questions; a read that failed is a
    dark row, never a week with no grill.
    """
    from sd_db import today

    try:
        found = today.grill(connection)
    except (SdDbError, sqlite3.Error) as failure:
        return [dark_row("grill", str(failure) or "the grill items could not be read")]
    return [{"id": f"grill:{row['id']}", "kind": "item", "rank": QUIET, "item": row["id"], "repo": row["repo"],
             "state": "grill ready", "what": f"Grill ready: {row['questions']} "
             f"{'question' if row['questions'] == 1 else 'questions'}", "detail": "say 'grill' in a fresh session",
             "source": "tasks", "at": row["at"]} for row in found]


def stranded_rows(connection: sqlite3.Connection, now: str) -> list[dict]:
    """Each item `sd_db.today.stranded` reads as stranded, in progress with nothing to move it, as a look Needs you
    row naming its last build and lane status; two or more fold into one group (pack sd:10167). A read that
    failed is a dark row, never none stranded."""
    from sd_db import today

    try:
        found = today.stranded(connection, now=now)
    except (SdDbError, sqlite3.Error) as failure:
        return [dark_row("stranded", str(failure) or "the stranded items could not be read")]
    rows = [{"id": f"stranded:{row['id']}", "kind": "item", "rank": ATTENTION, "item": row["id"], "repo": row["repo"],
             "state": "stranded", "what": f"#{row['id']} {row['title']}", "detail": row["why"], "source": "tasks",
             "at": row["at"]} for row in found]
    if len(rows) < 2:
        return rows
    return [_group("group:stranded", f"{len(rows)} stranded in progress", ", ".join(f"#{row['item']}" for row in rows[:4]),
                   ATTENTION, rows, source="tasks")]


def preview_rows(connection: sqlite3.Connection, now: str) -> list[dict]:
    """Each preview item whose size is not fine (sd:16351, `preview.size_rows`), as a look Needs you row with what to do; a
    size that did not read is a queued one. None while preview mode's own switch is off; a read that failed is a dark row."""
    from .preview import size_rows

    try:
        found = size_rows(connection, now)
    except (SdDbError, sqlite3.Error, RuntimeError, OSError, ValueError, TypeError, KeyError) as failure:
        return [dark_row("preview", str(failure) or "the size of the preview items could not be read")]
    return [{**row, "rank": QUIET if row["state"] == "size not read" else ATTENTION} for row in found]


def triage_rows(connection: sqlite3.Connection) -> list[dict]:
    """The decision queues (`triage.QUEUES`) as one queued Needs you row (sd:8013): how many rows wait in each, each linking its home.

    None waiting raises no row; a read that failed is a dark row, never an empty queue. Today's Decisions (question
    notes) are apart: these are store rows waiting on a stage move. Topics are decided on Briefs' own page and news leads on
    Decide, so each goes with its plugin (sd:16354, sd:16357).
    """
    from sd_db import records

    from . import v2
    from .triage import QUEUES

    home = {"topic": "Briefs", "lead": "Decide"}
    try:
        links = [{"label": label, "n": n, "href": href} for kind, stage, label, href in QUEUES
                 if (kind not in home or home[kind] in v2.SECTIONS) and (n := len(records.list_rows(connection, kind, stage=stage)))]
    except (SdDbError, sqlite3.Error, ValueError) as failure:
        return [dark_row("queues", str(failure) or "the decision queues could not be read")]
    if not links:
        return []
    return [{"id": "triage", "kind": "triage", "rank": QUIET, "source": "queues", "links": links,
             "what": f"{sum(link['n'] for link in links)} waiting on a decision",
             "detail": " \u00b7 ".join(f"{link['label']} {link['n']}" for link in links)}]


#: How many ideas Today's line asks the operator to decide each day (sd:11222): the queue's first few, not all of it.
DAILY_IDEAS = 5


def decide_rows(connection: sqlite3.Connection, now: str) -> list[dict]:
    """Today's "to decide" bar (sd:11222): up to `DAILY_IDEAS` ideas from Decide's queue, one row linking the Ideas tab.

    The count is the tab's (`tasks_screen.ideas_waiting`), so the two agree; none waiting raises no row, and a read that
    failed is a dark row, never an empty queue. With the Decide plugin off (sd:16357) there is no queue to link."""
    from . import v2
    from .tasks_screen import ideas_waiting

    if "Decide" not in v2.SECTIONS:
        return []
    try:
        waiting = ideas_waiting(connection, now=now)
    except (SdDbError, sqlite3.Error, ValueError, TypeError, KeyError) as failure:
        return [{**dark_row("queues", str(failure) or "the ideas could not be read"), "id": "dark:ideas",
                 "what": "ideas not read for the to-decide line"}]
    if not waiting:
        return []
    take = min(DAILY_IDEAS, waiting)
    return [{"id": "decide-ideas", "kind": "triage", "rank": QUIET, "source": "queues",
             "what": f"{take} to decide today",
             "detail": f"{take} of {waiting} {'idea waits' if waiting == 1 else 'ideas wait'} on Decide",
             "links": [{"label": "Ideas", "n": waiting, "href": "/decide?area=all#view=ideas"}]}]


def writing_rows(connection: sqlite3.Connection) -> list[dict]:
    """Today's Writing line (sd:11230): "Writing: N in review, N ready to publish", the open pieces waiting on the
    operator, each stage a link to the sdw plugin's Board at it (pack sd:11262); no line when none waits, and a read
    that failed is a dark row, never zero."""
    from sd_db import writing

    try:
        stages = [piece["stage"] for piece in writing.list_pieces(connection)]
    except (SdDbError, sqlite3.Error) as failure:
        return [{**dark_row("queues", str(failure) or "the pieces could not be read"), "id": "dark:writing",
                 "what": "pieces not read for the Writing line"}]
    review, ready = stages.count("review"), stages.count("ready")
    if not review and not ready:
        return []
    return [{"id": "writing", "kind": "triage", "rank": QUIET, "source": "queues",
             "what": f"Writing: {review} in review, {ready} ready to publish", "detail": "pieces wait on you",
             "links": [{"label": label, "n": n, "href": f"/sdw/writing?stage={stage}"}
                       for label, stage, n in (("Review", "review", review), ("Ready", "ready", ready)) if n]}]


def needs(rows: list[dict], *, work: list[dict], live: set[int], today: str, lanes: list[dict],
          briefs: list[dict]) -> list[dict]:
    """Needs you (sd:5921): every fact that asks the operator to act, ranked in the bands, as one list.

    `rows` are the rows each source already raised and the snooze left: Now's, the reports' and the mail's. The work
    items, the briefs and the lanes' blocked entries are made rows here. Each row names its `lamp`, the Today lamp
    whose filter shows it. Ordered on band, then rank, then id, so the list does not reshuffle between reads.
    """
    found = [*rows, *work_needs(work, live, today), *brief_needs(briefs, today), *lane_rows(lanes)]
    out = []
    for row in found:
        row = {**row, "band": row.get("band") or band(row["rank"]), "lamp": LAMP.get(row.get("source"), "")}
        if row.get("group"):
            row["members"] = [{**member, "band": band(member["rank"]), "lamp": row["lamp"]} for member in row["members"]]
        out.append(row)
    return sorted(out, key=lambda row: (BANDS.index(row["band"]), row["rank"], row["id"]))


def _lanes(connection, now: str) -> dict:
    from . import queue_screen

    return queue_screen.shared(connection, now=now)


def lane_summary(queue: dict) -> dict:
    """What Today's Lane and Gate lamps read from Queue's document (sd:5921)."""
    states: dict[str, int] = {}
    landed_in = set()
    problems = [p for p in queue.get("problems") or [] if isinstance(p, dict)] if isinstance(queue.get("problems"), list) else []
    for lane in queue.get("lanes") or []:
        for row in lane.get("rows") or []:
            states[row["state"]] = states.get(row["state"], 0) + 1
            if row["state"] == "landed":
                landed_in.add(lane["repo"])
    return {"merging": states.get("merging", 0), "next": states.get("next", 0), "blocked": states.get("blocked", 0),
            "tripped": states.get("tripped", 0),
            "landed": states.get("landed", 0), "landed_lanes": len(landed_in), "gates": queue.get("gates") or {},
            "load": queue.get("load") or {}, "unread": len(problems),
            # Today's Retry claims a fresh read only for a checkout this list leaves out (pack sd:7315).
            "unread_paths": [str(p["repo"]) for p in problems if p.get("repo")],
            "unread_why": "; ".join(f"{Path(str(p.get('repo') or '?')).name}: {p.get('error') or 'no reason given'}" for p in problems[:3])}


def motion(connection: sqlite3.Connection, active: dict, lanes: list[dict]) -> dict:
    """A live row's Details and Fix (sd:6714; the Queue view's since pack sd:7234): each session row gains its item's
    kind and revision, and its place in a lane.

    `lane` is "<repo>: <state>", with the position for a next entry, or "" when no lane lists the item. An item whose
    revision could not be read has "" there, so Fix says it is off rather than post a stale click.
    """
    rows = active.get("rows") or []
    numbers = sorted({row["item"] for row in rows})
    try:
        revisions = reads.revisions(connection, numbers) if numbers else {}
        kinds = {number: (reads.item_by_id(connection, number) or {"kind": ""})["kind"] for number in numbers}
    except (SdDbError, sqlite3.Error):
        revisions, kinds = {}, {}
    place: dict[int, str] = {}
    for lane in lanes:
        for entry in lane.get("rows") or []:
            if entry.get("item") is not None and entry.get("state"):
                state = f"next, position {entry['position']}" if entry["state"] == "next" else entry["state"]
                place.setdefault(entry["item"], f"{lane['repo']}: {state}")
    for row in rows:
        row.update(revision=revisions.get(row["item"], ""), item_kind=kinds.get(row["item"], ""),
                   lane=place.get(row["item"], ""))
    return active


TRACK_HOURS = 24
#: The Timeline's longer range (pack sd:7681): the track carries this many days of marks, and its 24h / 7d tiles
#: pick which part the page draws.
TRACK_DAYS = 7


def track(connection: sqlite3.Connection, now: str, *, rows: list[dict], briefs: list[dict], active: dict,
          lane: dict) -> dict:
    """The day track (sd:5921): the last `TRACK_DAYS` days, rolling, as marks in four lanes, and its key's four counts.

    Landed is each item a merge delivered (`sd_db.today.delivered`); Jobs each failed run at its log time; Briefs each new
    brief at its filing; Live each session running now, from its start or
    the window's, whichever is later. Every mark names its row. `since` starts the 7 days and `day` the last 24 hours,
    which the key's Landed counts. A read that failed is `error`, so the page
    says the track was not read, never an empty day.
    """
    from sd_db import today

    end = datetime.fromisoformat(now.replace("Z", "+00:00"))
    since, until = _utc((end - timedelta(days=TRACK_DAYS)).timestamp()), _utc(end.timestamp())
    day = _utc((end - timedelta(hours=TRACK_HOURS)).timestamp())
    week = (end + timedelta(days=7)).strftime("%Y-%m-%d")

    def within(marks):
        return sorted((mark for mark in marks if mark["at"] and since <= mark["at"] <= until), key=lambda mark: mark["at"])

    try:
        delivered = today.delivered(connection, now=now, hours=TRACK_DAYS * 24)
        due = sum(1 for row in today.planned(connection, now=now) if row["due"] <= week)
        blocked = len(today.blocked(connection))
    except (SdDbError, sqlite3.Error, KeyError, TypeError) as failure:
        return {"error": str(failure) or "the delivered, planned and blocked items could not be read"}
    marks = {
        # The delivery's own time, as Activity's wall reads it: a later close by hand is not a landing (sd:16450).
        "landed": within({"at": _utc(row.get("landed") or row["at"]), "id": f"item:{row['id']}", "item": row["id"],
                          "what": f"sd:{row['id']} {row.get('title') or ''}".strip()} for row in delivered),
        "jobs": within({"at": row.get("at"), "id": row["id"], "what": row["what"]}
                       for row in rows if row["kind"] == "job" and row.get("state") == "failed"),
        "briefs": within({"at": _utc(row["at"]) if row.get("at") else None, "id": row["id"], "what": row["subj"]}
                         for row in briefs),
        # A session running now is live however long ago it started (sd:6710): it spans from the window's start.
        "live": within({"at": max(_utc(row["started"]), since) if row.get("started") else None,
                        "id": f"session:{row['item']}:{n}",
                        "item": row["item"], "what": f"sd:{row['item']} {row['session']}"}
                       for n, row in enumerate(active.get("rows") or [])),
    }
    return {"since": since, "day": day, "until": until, **marks,
            "key": {"landed": sum(1 for mark in marks["landed"] if mark["at"] >= day), "landing": lane["merging"] + lane["next"], "due_week": due,
                    "blocked": blocked}}


#: The spend line's trend (sd:6031): this many 24-hour windows, the last one ending at the read.
SPEND_DAYS = 7


def _at(stamp) -> datetime | None:
    found = _utc(stamp)
    return datetime.fromisoformat(found.replace("Z", "+00:00")) if found else None


def spend(connection: sqlite3.Connection, now: str) -> dict:
    """Today's spend line (sd:6031): what the cost table says was spent in each of the last `SPEND_DAYS` 24-hour
    windows, oldest first, the last ending at the read, as the day track's 24 hours do; `day` is the last, `week` all.

    Visibility only, no cap (grill Q59). A read that failed is `error`, so the page says spend was not read, never $0.
    """
    end = _at(now)
    since = end - timedelta(days=SPEND_DAYS)
    try:
        rows = reads.spent_since(connection, since=_utc(since.timestamp()))
    except (SdDbError, sqlite3.Error) as failure:
        return {"error": str(failure) or "the cost table could not be read"}
    days = [0.0] * SPEND_DAYS
    for row in rows:
        at = _at(row["timestamp"])
        if at is not None and since < at <= end:
            days[SPEND_DAYS - 1 - int((end - at) / timedelta(days=1))] += float(row["usd"])
    return {"day": round(days[-1], 2), "week": round(sum(days), 2), "days": [round(day, 2) for day in days], "error": ""}


#: The digest's merged lines (sd:6002): at most this many repos, the rest counted in `more`.
DIGEST_LINES = 5


def digest(connection: sqlite3.Connection, now: str, *, rows: list[dict], lanes: list[dict],
           unread: dict[str, str] | None = None) -> dict:
    """Since yesterday (sd:6002), the overnight card (grill Q32): what changed in the day track's 24 hours.

    `merged` is one line per repo, most merges first, each with its count and newest titles, at most `DIGEST_LINES`;
    `more` counts the repos left out, and `prs` is every merged item with its PR, folded under the lines. `failed` is
    each failed job and blocked lane entry with its why and one fix; `questions` counts the decisions waiting on Decide.
    A read that failed is `error`, so the card says the digest was not read, never a quiet night. `unread` names the
    job and lane reads that failed, each with its reason; `unknown` joins them, since `failed` then lists only what
    was read (sd:6259).
    """
    from sd_db import today

    try:
        landed = today.delivered(connection, now=now, hours=TRACK_HOURS)
        questions = len(today.decisions(connection)) + today.review_questions(connection)
    except (SdDbError, sqlite3.Error, KeyError, TypeError) as failure:
        return {"error": str(failure) or "the merged items and questions could not be read"}
    def repo(row):
        return Path(row["repo"]).name if row.get("repo") else "no repo"

    by_repo: dict[str, list[dict]] = {}
    for row in landed:
        by_repo.setdefault(repo(row), []).append(row)
    ranked = sorted(by_repo.items(), key=lambda pair: -len(pair[1]))
    failed = [{"what": row["what"], "why": (row.get("triage") or {}).get("why") or row["detail"], "fix": f"Retry it from Today, or run: {row['retry']}"}
              for row in rows if row["kind"] == "job" and row.get("state") == "failed"]
    failed += [{"what": row["what"], "why": row["detail"], "fix": "Retry it in Needs you or on Queue"} for row in lane_rows(lanes)]
    return {"merged": [{"repo": name, "n": len(found), "titles": [row.get("title") or "" for row in found[:3]]}
                       for name, found in ranked[:DIGEST_LINES]],
            "more": max(0, len(ranked) - DIGEST_LINES),
            "prs": [{"item": row["id"], "title": row.get("title") or "", "repo": repo(row), "pr": row.get("pr")}
                    for row in landed],
            "failed": failed, "questions": questions, "error": "",
            "unknown": "; ".join(f"{name}: {why}" for name, why in (unread or {}).items() if why)}


def digest_unread(sources: dict, queue: dict) -> dict[str, str]:
    """The job and lane reads the digest's `failed` could not cover: a collector that failed whole, or a repo whose
    lane Queue could not list, each with its reason (sd:6259)."""
    unread = {name: sources[name] for name in ("jobs", "lane") if sources.get(name)}
    problems = queue.get("problems") if isinstance(queue, dict) else None
    for problem in problems if isinstance(problems, list) else []:
        if isinstance(problem, dict) and isinstance(problem.get("repo"), str) and problem["repo"]:
            unread[f"lane {Path(problem['repo']).name}"] = str(problem.get("error") or "no reason given")
    return unread


#: Each build step as the stage Today names (sd:6003): the builder works, the review reads, the lane holds the branch.
STAGE = {"claimed": "building", "worktree": "building", "building": "building", "fixing": "building",
         "reviewing": "review", "enqueuing": "lane", "enqueued": "lane", "checking": "lane", "cleaning": "lane"}
#: Past runs a builder's ETA needs before Today names one.
ETA_RUNS = 3


def queues(connection: sqlite3.Connection, now: str) -> dict:
    """The Queues panel (pack sd:6946): `sd_db.today.queues`, ready items, builds and the lane in one list, as
    `sd today` prints it, and `suggested`, what sd-next offers next, which the Queue view's Suggested rows show
    (pack sd:7314). A read that failed is `error`, so the page says the queues were not read, never empty; the
    suggested read has its own, `suggested_error`, so its failure is not told as the lane's (sd:15996)."""
    from sd_db import today

    found, reading = {"rows": [], "suggested": [], "error": "", "suggested_error": ""}, "error"
    try:
        found["rows"] = today.queues(connection, now=now)
        reading = "suggested_error"
        found["suggested"] = today.suggested(connection, now=now, queued=found["rows"])
    except (SdDbError, sqlite3.Error, ValueError, TypeError, KeyError) as failure:
        found[reading] = str(failure) or "the queues could not be read"
    return found


#: sd:10915: an advisory item is a `task-ref` item whose ref starts with one of these. One prefix for every filing
#: path, the weekly sweep's too (sd:11244); migration 053 retagged the older spellings.
ADVISORY_REFS = ("advisory:",)
#: The setting row that keeps the Queue view's Advisories toggle: `on` shows them; unset hides them (the operator's pick).
ADVISORY_KEY = "dashboard.queue_advisories"
ADVISORY_TEXT = ("Whether Today's Queue view lists advisory items, those whose ref starts advisory: "
                 "(sd:10915): on shows them; unset hides them. The view's Advisories toggle edits it too.")


def advisories(connection: sqlite3.Connection) -> dict:
    """The Queue view's advisory filter (sd:10915): `ids`, the open advisory items; `row`, the setting row the toggle
    posts back as `before`; `show`, whether they show. A read that failed is `error`, and the page hides nothing."""
    from sd_db import writes

    try:
        row = writes.read_settings(connection, [ADVISORY_KEY]).get(ADVISORY_KEY)
        ids = sorted(found["id"] for ref in ADVISORY_REFS for found in reads.ref_items(connection, ref)
                     if found["status"] != "done")
    except (SdDbError, sqlite3.Error) as failure:
        return {"key": ADVISORY_KEY, "ids": [], "row": None, "show": True,
                "error": str(failure) or "the advisory items could not be read"}
    return {"key": ADVISORY_KEY, "ids": ids, "row": row, "show": row == "on", "error": ""}


#: The setting row that names the zone the dashboard shows times in (sd:11406): an IANA name such as Europe/Lisbon.
DISPLAY_ZONE_KEY = "display.timezone"
DISPLAY_ZONE_TEXT = ("The time zone the dashboard shows times in, an IANA name such as Europe/Lisbon (sd:11406). "
                     "Unset is the browser's own zone.")


def display_zone(connection: sqlite3.Connection) -> dict:
    """`{name, error}`: the zone `display.timezone` names, or None for the browser's own. A row that names no zone, or
    a read that failed, is `error`, and the page shows the browser's zone and says why."""
    from zoneinfo import ZoneInfo

    from sd_db import writes

    try:
        name = writes.read_settings(connection, [DISPLAY_ZONE_KEY]).get(DISPLAY_ZONE_KEY)
    except (SdDbError, sqlite3.Error) as failure:
        return {"name": None, "error": f"{DISPLAY_ZONE_KEY} not read: {failure}"}
    if name is None:
        return {"name": None, "error": ""}
    try:
        ZoneInfo(name)
    except (ValueError, KeyError, OSError):  # ZoneInfoNotFoundError is a KeyError
        return {"name": None, "error": f"{DISPLAY_ZONE_KEY} {name!r} names no time zone"}
    return {"name": name, "error": ""}


def builders(connection: sqlite3.Connection, now: str) -> dict:
    """The builder runs a live row's and a run's Details read (sd:6003): each open headless build run
    (`sd_db.build`), oldest first, with its items,
    its stage, when it started, its ETA from past runs and what it spent so far; then each open teammate run
    (`_teammate`, pack sd:7221).

    The ETA is the start plus the median claim-to-release time of the last `done` runs, once there are `ETA_RUNS`;
    before that `eta` is None and `eta_why` says so. `state` comes from the run row, never from a quiet stream: an
    outcome the run ended with and still holds (`blocked`, `abandoned`), else `stalled` when its supervisor's beat is
    past `build.STALE_SECONDS` (the reap's own test; `enqueued` has no supervisor), else `running`. A read that failed
    is `error`, so the page says builders were not read, never that none run.
    """
    from statistics import median

    from sd_db import build, teammate

    clock = _at(now)
    try:
        runs = build.open_runs(connection)
        past = build.finished_seconds(connection) if runs else []
        usual = median(past) if len(past) >= ETA_RUNS else None
        rows = []
        for run in runs:
            started = _at(run["created_at"])
            if started is None:
                raise ValueError(f"build run {run['id']} has no start time")
            items = []
            for member in build.run(connection, run["id"])["members"]:
                item = reads.item_by_id(connection, member["item"])
                items.append({"item": member["item"], "title": item["title"] if item else "", "build": member["id"]})
            # A beat stamped too far ahead has no age and reads stalled (`build._lead_age`, sd:7986).
            quiet = build._lead_age(run["heartbeat_at"] or run["created_at"], now)
            stalled = run["step"] != "enqueued" and (quiet is None or quiet >= build.STALE_SECONDS)
            rows.append({"run": run["id"], "repo": Path(run["repo"]).name, "items": items, "step": run["step"] or "claimed",
                         "stage": STAGE.get(run["step"] or "claimed", run["step"]), "model": run["model"] or "",
                         "started": _utc(started.timestamp()), "elapsed": active_sessions.elapsed(int((clock - started).total_seconds())),
                         "eta": _utc((started + timedelta(seconds=usual)).timestamp()) if usual is not None else None,
                         "eta_why": f"median of the last {len(past)} done runs" if usual is not None
                         else f"{len(past)} done {plural(len(past), 'run', 'runs')} so far; an ETA needs {ETA_RUNS}",
                         "state": run["outcome"] or ("stalled" if stalled else "running"),
                         "quiet": int(quiet) if quiet is not None else None, "usd": round(build.run_spent(connection, run["id"]), 2)})
        rows += [_teammate(connection, run, clock) for run in teammate.open_runs(connection)]
    except (SdDbError, sqlite3.Error, ValueError, TypeError, KeyError) as failure:
        return {"rows": [], "error": str(failure) or "the build runs could not be read"}
    return {"rows": rows, "error": ""}


def _teammate(connection: sqlite3.Connection, run: dict, clock: datetime) -> dict:
    """One open teammate run (`sd_db.teammate`, pack sd:7221) in a builder row's shape, `teammate` true, with its
    worktree and branch, and its budget's end as `eta`. It is `stalled` once that end has passed, and its
    `eta_why` reads overdue (`teammate.overdue`) past its grace too."""
    from sd_db import teammate

    started, due = _at(run["created_at"]), _at(teammate.due(run))
    if started is None:
        raise ValueError(f"teammate run {run['id']} has no start time")
    beat = _at(run["heartbeat_at"] or run["created_at"])
    quiet = (clock - beat).total_seconds() if beat else None
    items = []
    for member in teammate.members(connection, run["build"]):
        item = reads.item_by_id(connection, member["item"])
        items.append({"item": member["item"], "title": item["title"] if item else "", "build": member["id"]})
    return {"run": run["id"], "teammate": True, "repo": Path(run["repo"]).name, "items": items, "step": "building",
            "stage": "building", "model": "", "started": _utc(started.timestamp()),
            "elapsed": active_sessions.elapsed(int((clock - started).total_seconds())),
            "eta": _utc(due.timestamp()) if due else None,
            "eta_why": teammate.overdue(run, clock.isoformat()) or (
                f"its lead's {run['budget_minutes']} min budget" if due else "no budget recorded"),
            "state": "stalled" if due and clock >= due else "running",
            "quiet": int(quiet) if quiet is not None else None, "usd": 0.0,
            "worktree": run["work_path"], "branch": run["branch"]}


def runs_day(connection: sqlite3.Connection, now: str) -> dict:
    """`{rows, error}` for the day dial's builder band (sd:16445): each builder run that ended in the last 25 hours, the
    longest day a zone has; the page keeps its own day's. A run still building is in `builders`.

    A row is a run (`activity_reads.recent_runs`), not a build: a requeued build ran more than once. A bundle's run is
    one row, and so is a run lost at a lane step with the run that resumed it there: `run` is the later one's id.
    The build rows hold how the newest run ended; one that skipped its lead ended as the builds it delivered
    did. An earlier run has only its own outcome, and one the lane failed ended at its builder's last beat. `kind` is
    `failed`, `blocked` or `cancelled`, else `landed` when a merge delivered, before the next run, an item the run
    delivered, never one it skipped, which may land from a build of its own, and before a later build of that item
    started (`_others`): that merge is the later build's. Else `ended`, as a run waiting in the lane is. A read that failed is `error`, never no run.
    """
    from sd_db import activity_reads, build, build_lane, teammate

    try:
        clock = datetime.fromisoformat(now)
        since = clock - timedelta(hours=25)
        bundles: dict[int, dict[str, list[sqlite3.Row]]] = {}
        for row in activity_reads.recent_runs(connection, since=_utc(since.timestamp())):
            bundles.setdefault(row["build"], {}).setdefault(row["id"], []).append(row)
        merged = [(mark["item"], datetime.fromisoformat(mark["at"])) for mark in activity_screen.merges(connection, since, clock)]
        others = _others(bundles)
        rows = []
        for ident, bundle in bundles.items():
            runs: list[tuple[str, list[sqlite3.Row]]] = []
            for run, members in bundle.items():
                if members[0]["start_step"] not in build.LANE_STEPS:
                    runs.append((run, members))
                elif runs:
                    runs[-1] = (run, runs[-1][1])
            following: datetime | None = None
            for run, members in reversed(runs):
                lead, before = members[0], following
                started = following = _stamp(lead, "created_at")
                if before is None and lead["started"] and lead["ended"] and started >= _stamp(lead, "started"):
                    own = next((member for member in members if member["status"] == "done"), lead)
                    ended, kind = _stamp(own, "ended"), own["status"]
                    members = landing = [member for member in members if member["status"] == kind]
                elif lead["released_at"]:
                    ended = _stamp(lead, "heartbeat_at" if lead["step"] == "enqueued" and lead["heartbeat_at"] else "released_at")
                    kind = ("blocked" if lead["outcome"] in build.HELD else "failed" if lead["outcome"] in build.LOSSES
                            and lead["step"] not in build.LANE_STEPS else lead["outcome"])
                    # The build rows moved on: only a result that still names this run tells what it delivered.
                    mine = f"{build_lane.DELIVERED[0]}{lead['id']}{build_lane.DELIVERED[1]}"
                    landing = [member for member in members if (member["result"] or "").startswith(mine)]
                else:
                    continue
                if ended < since:
                    continue
                items = [member["item"] for member in members if member["item"]]
                if kind not in ("failed", "blocked", "cancelled"):
                    kind = "landed" if any(item == member["item"] and at >= started and (before is None or at < before)
                                           and not any(build != ident and started < begun <= at for begun, build in others.get(item, ()))
                                           for item, at in merged for member in landing) else "ended"
                rows.append({"run": run, "build": ident, "items": items, "repo": Path(lead["repo"] or "").name,
                             "teammate": lead["scope"] == teammate.SCOPE, "kind": kind,
                             "started": _utc(started.timestamp()), "ended": _utc(ended.timestamp())})
    except (SdDbError, sqlite3.Error, ValueError, TypeError, KeyError) as failure:
        return {"rows": [], "error": str(failure) or "the ended build runs could not be read"}
    return {"rows": sorted(rows, key=lambda row: (row["build"], row["started"])), "error": ""}


def _others(bundles: dict[int, dict[str, list[sqlite3.Row]]]) -> dict[int, list[tuple[datetime, int]]]:
    """Each item's runs as `(start, build)`, an open run too: a merge at or after a later build's start is not an
    earlier build's (review of sd:16445). A build's own later run bounds it in `runs_day`."""
    found: dict[int, list[tuple[datetime, int]]] = {}
    for ident, bundle in bundles.items():
        for members in bundle.values():
            for member in members:
                if member["item"]:
                    found.setdefault(member["item"], []).append((_stamp(members[0], "created_at"), ident))
    return found


def _stamp(row: sqlite3.Row, name: str) -> datetime:
    """The run stamp `name`; one that is no time fails the read, never drops the run."""
    at = _at(row[name])
    if at is None:
        raise ValueError(f"build run {row['id']} has {name} {row[name]!r}, which is no time")
    return at


def _mail(connection: sqlite3.Connection, now: str) -> dict:
    """Your mail, from the mail plugin (sd:13652). Without it, a repo that names a mail alias makes the mail unread,
    never none; with no such repo there is nothing to say."""
    try:
        return pack_module("sd_mail_today_mail").document(connection, now=now)
    except ImportError as error:
        why = str(error)
    try:
        wanted = any(repos.mail_aliases(connection, row["path"]) for row in repos.registered(connection))
    except (SdDbError, sqlite3.Error):
        wanted = True
    return {"mail": [], "mail_more": 0, "mail_unread": [], "mail_error": why if wanted else ""}


def document(connection: sqlite3.Connection, *, now: str, fleet=None, jobs=None, jev=None, herdr=None,
             lanes=None) -> dict:
    """The merged, ranked, banded rows, and what each source said if it said nothing.

    `fleet` is `fleet.collect`'s shape, `area -> document`, and the seam
    a test fills; the default runs the child. `jobs` is an operations
    backend, `operations.LaunchdBackend` by default. Each source is guarded
    on its own so one collector's failure is one row and the others still
    answer. `sources` carries the empty string for a source that was read
    and the reason for one that was not, the same text its row shows.
    `jev` is the command `job_failures.shadow` asks about failed jobs, in
    the background and without changing a row; None, the default, asks nothing.
    A row the operator snoozed (sd:1896) is in `snoozed`, with its `until`,
    and not in `rows`; `snooze_error` says why none could be read.
    `work` is the work items `sd today` lists (sd:3271), snoozed on the same page: a snoozed item is in `snoozed`
    with its `until` and not in `work`; `work_error` says why the items could not be read, and is never an empty list.
    `active` is Working now (sd:3466), `active_sessions.document` over the sessions document this read already holds;
    `herdr` is its seam for the live agents.
    `observed` holds, for each fleet area the read came from the server's snapshot, when that area was read (`at`)
    and why its newest read failed (`stale`, else None); the page says both (sd:4955).
    `mail` is Your mail (sd:4191), the mail plugin's `sd_mail_today_mail.document` (`_mail`): the mail threads waiting on the operator under each repo's aliases,
    with `mail_more`, `mail_unread` and `mail_error` saying what is left out and why.
    `problems` and `briefs` are `today_reports.document`: the open reports that ask for a person, and the briefs of the
    last week not marked seen (a Today snooze), each with its `_more` and `_error`.
    `needs` is Needs you (sd:5921, `needs`): Now's rows, the reports, the mail, each lane's blocked entries and the
    work and briefs as group rows, ranked in one list; the badge counts its rows and nothing else. `lane` is what the
    Lane and Gate lamps read (`lane_summary`); `lanes` is the seam for Queue's document, `queue_screen.document` by
    default, and a lane read that failed is a dark `lane` row, as a dark collector is.
    `spend` is the spend line (sd:6031, `spend`): the last 24 hours and the 7-day trend from the cost table.
    `queues` is the Queues panel (pack sd:6946, `queues`): ready items, build queue and merge lane in one list.
    `advisories` is the Queue view's advisory filter (sd:10915, `advisories`): the open advisory items and its row.
    `builders` is the builder runs Details read (sd:6003, `builders`): each open build run's items, stage, start and ETA.
    `jobs_day` is the day dial's job band (pack sd:15867, `jobs_day`): each job's slots around today and its last result.
    `runs_day` is its builder band's finished runs (sd:16445, `runs_day`): each with its start, its end and how it ended.
    `digest` is Since yesterday (sd:6002, `digest`): merged per repo, failed with why and fix, questions waiting.
    The flaky heads (pack sd:7663, `flaky_rows`) are look rows in `needs`, a group of two or more; a lane read that failed,
    or lane entries it could not read (pack sd:7706), is the partial `dark:flaky` row.

    The document's reads share one scan of the lane's rows (sd:15990, `lane_read_once`): fourteen took half of it.
    """
    with lane_read_once(connection):
        return _document(connection, now=now, fleet=fleet, jobs=jobs, jev=jev, herdr=herdr, lanes=lanes)


def _document(connection: sqlite3.Connection, *, now: str, fleet, jobs, jev, herdr, lanes) -> dict:
    collect_area, kept = fleet or fleet_module.collect, {}

    def read(area):
        kept[area] = collect_area(area)
        return kept[area]

    rows: list[dict] = []
    scheduled: list[dict] = []
    sources: dict[str, str] = {}
    for source, collect in (("repos", lambda: _repos(read)),
                            ("sessions", lambda: _sessions(read)),
                            ("prs", lambda: _prs(connection, now)),
                            ("jobs", lambda: _jobs(connection, jobs or operations.LaunchdBackend(), scheduled))):
        try:
            found = collect()
        except (OSError, ValueError, TypeError, KeyError, SdDbError, sqlite3.Error) as failure:
            reason = str(failure) or f"{source} collector failed without a reason"
            sources[source] = reason
            rows.append(dark_row(source, reason))
            continue
        sources[source] = ""
        rows.extend(found)
    job_failures.shadow(rows, jev)
    snoozes, snooze_error = snooze.held(connection, now=now)
    shown, snoozed = snooze.split("today", [{**row, "band": band(row["rank"])} for row in merge(rows)], snoozes)
    try:
        items, work_error = work_rows(connection, now), ""
    except (SdDbError, sqlite3.Error) as failure:
        items, work_error = [], str(failure) or "the work items could not be read"
    work, work_snoozed = snooze.split("today", items, snoozes)
    from . import v2

    if herdr is None and not v2.sessions():  # off: nothing asks herdr (sd:16358)
        herdr = list
    active = active_sessions.document(connection, now=now, sessions=kept.get("sessions") or {},
                                      sessions_error=sources["sessions"], herdr=herdr)
    # When each fleet area was read, and why its newest read failed, from the server's snapshot (sd:4955).
    # `refreshing`: the snapshot answered an area that aged out, and reads it again (sd:15865).
    observed = {area: {"at": found.get("observed"), "stale": found.get("stale")} | ({"refreshing": True} if found.get("refreshing") else {})
                for area, found in kept.items()
                if isinstance(found, dict) and found.get("observed")}
    reported = today_reports.document(connection, now=now, snoozes=snoozes)
    mail = _mail(connection, now)
    try:
        queue, sources["lane"] = (lanes or _lanes)(connection, now), ""
    except (OSError, ValueError, TypeError, KeyError, SdDbError, sqlite3.Error) as failure:
        queue, sources["lane"] = {}, str(failure) or "lane collector failed without a reason"
    # Reports and mail snooze as Now's rows do; a lane entry does not: Retry or Cancel ends it, on Today or on Queue.
    reports, reports_snoozed = snooze.split("today", report_rows(reported["problems"]), snoozes)
    threads, mail_snoozed = snooze.split("today", mail_rows(mail["mail"]), snoozes)
    live = {row["item"] for row in active.get("rows") or []}
    # The flaky heads (pack sd:7663): a read that failed, or entries it could not read (pack sd:7706), is a partial lane
    # row, so the Lane lamp reads unknown, never 0.
    try:
        flakes, unreadable = flaky_rows(connection, now)
        flaky_unread = (f"{unreadable} lane {'entry' if unreadable == 1 else 'entries'} could not be read, so a flaky "
                        "head among them is not listed") if unreadable else ""
    except (OSError, ValueError, TypeError, KeyError, SdDbError, sqlite3.Error) as failure:
        flakes, flaky_unread = [], str(failure) or "the lane entries could not be read"
    flaky_dark = [{**dark_row("lane", flaky_unread), "id": "dark:flaky", "what": "lane not read for flaky heads",
                   "partial": True}] if flaky_unread else []
    # The dark rows a part read raises snooze as a dark collector does (sd:5954): each carries its `seen`, and a snoozed
    # one names its lamp, so the lamp still reads unknown (sd:5939).
    dark, dark_snoozed = snooze.split("today", [*([dark_row("lane", sources["lane"])] if sources["lane"] else []),
                                                *unread_rows(sources, kept, queue, active, reported, mail), *flaky_dark],
                                      snoozes)
    # The Grill ready row snoozes as a work item does: its seen is its question count (pack sd:6235).
    grills, grill_snoozed = snooze.split("today", grill_rows(connection), snoozes)
    flakes, flaky_snoozed = snooze.split("today", flakes, snoozes)
    previews, previews_snoozed = snooze.split("today", preview_rows(connection, now), snoozes)
    held = [{**row, "lamp": LAMP.get(row["source"], "")} if row["kind"] == "dark" else row
            for row in snoozed + dark_snoozed + work_snoozed + reports_snoozed + mail_snoozed + grill_snoozed
            + flaky_snoozed + previews_snoozed]
    stuck = stranded_rows(connection, now)
    # A stranded item is its own look row, not one of the quiet "in progress, no session" (pack sd:10167).
    held_items = {member["item"] for row in stuck for member in row.get("members") or [row] if member.get("item")}
    listed = needs([*shown, *dark, *report_needs(reports), *threads, *grills, *flaky_needs(flakes), *triage_rows(connection), *decide_rows(connection, now), *writing_rows(connection),
                    *stuck, *previews],
                   work=[row for row in work if row.get("item") not in held_items], live=live, today=now[:10], lanes=queue.get("lanes") or [], briefs=reported["briefs"])
    summary = lane_summary(queue)
    motion(connection, active, queue.get("lanes") or [])
    return {"now": now, "sources": sources, "observed": observed, "rows": shown, "active": active,
            "snoozed": held, "snooze_error": snooze_error,
            "work": work, "work_error": work_error, "needs": listed, "lane": summary,
            "track": track(connection, now, rows=rows, briefs=reported["briefs"], active=active, lane=summary),
            "digest": digest(connection, now, rows=rows, lanes=queue.get("lanes") or [],
                             unread=digest_unread(sources, queue)),
            "spend": spend(connection, now),
            "builders": builders(connection, now), "queues": queues(connection, now), "advisories": advisories(connection),
            "jobs_day": jobs_day(scheduled, now, sources["jobs"], rows), "runs_day": runs_day(connection, now),
            "zone": display_zone(connection), "attention": _attention(listed), **mail, **reported}


def _attention(rows: list[dict]) -> dict:
    """The rail badge (sd:3446): Needs you's broken rows, else its look rows (sd:5921). A group is one row, and the badge
    counts nothing the list does not show. The decisions that wait count on Decide's badge (sd:5781)."""
    warning = sum(row["band"] == "broken" for row in rows)
    caution = sum(row["band"] == "look" for row in rows)
    if warning:
        return {"state": "warning", "n": warning, "what": "broken rows"}
    if caution:
        return {"state": "caution", "n": caution, "what": "rows to look at"}
    return {"state": "ok", "n": 0, "what": "rows"}


