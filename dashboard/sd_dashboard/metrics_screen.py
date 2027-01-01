"""Metrics: the readings behind the default UI's Metrics page (sd:2119).

The page is the built-in plugin `plugins/metrics` (sd:16362); it holds no data. It reads one JSON document, `/api/metrics`, built here by
`document` from the reads the retired Usage and Progress areas made:

- `usage`: the month as `sd usage --json` prints it (`usage.read`), so the page and the CLI cannot disagree about a
  dollar (requirement 6). Dollars are the month to date, not a week: a week of spend would be a second computation
  of the same ledger. `?month=` names another month (pack sd:7524).
- `trend`: each provider's spent dollars per day for the last week
  (`reads.spend_days`, sd:14281); its `window` is the vendor window the week lamps read.
- `numbers`: the week's four numbers (`weekly.weekly_numbers`).
- `scorecard`: the providers this month (`reads.scorecard`).
- `age`: open items by days in their current status (`reads.age_histogram`).
- `observed`: observed workflow activity (`reporting.metrics`).
- `ci`: the lane's gate runs over the page's range (`CI_DAYS`), per repository (`_ci`, sd:5473). The flaky heads
  moved to Today's Needs you (`flaky`, pack sd:7663).
- `lanes`: each managed repository's lane over the last 7 days (`times`, pack sd:6006, moved from Queue in pack
  sd:7233): the median wait from enqueue to claim, the median gate time (the speculative gate plus the prepare step)
  and the slowest entry, enqueue to end, read from each entry's history rows by the pack's `sd_lane.lane_times`. A
  median wait past the 30 min target (pack sd:7412) is `over`: the lane runner files the parallel-lanes question
  then. The range leaves it at 7 days, as it leaves Age.
- `prs`: pull-request waits from each item's PR lane notes (`_prs`, pack sd:7859): the time on you and on reviewers,
  the median first PR to merge, and the same per repository with its pull requests. Only the operator's count:
  authored or asked to review by name (sd:8084). All time, whatever the range.
- `reviews`: per item, its review rounds (blocking and clean, build and lane) and their tokens and API-equivalent USD,
  summed over all its runs (`reads.review_costs`, sd:10401), the `REVIEWS_MAX` costliest first. All time.
- `rounds`: per managed repository, the fix rounds of its newest reviewed builds (`waste_reads.repo_fix_rounds`, sd:16535).
- `fixes`: per repository, of the items first landed in the last `FIX_RATE_DAYS`, the share a follow-up fix cited
  within `FIX_DAYS` (`fix_rate`, sd:11191), and the same per week of landing.
- `asks`: per local day over the last `ATTENTION_DAYS`, the questions filed, the median time to the decision that
  answers each, and the lead rulings with those an operator decision later reversed (`operator_attention`, sd:11193).
- `costs`: per repository, what each pull request the lane delivered in the last `COST_DAYS` cost, median and p90,
  and split by phase: build, review, fix and lane (`delivery_costs`, sd:11192).
- `accuracy`: per reviewer (lead or lane, and its backend), the blocking findings it first raised in the last
  `ACCURACY_DAYS` and what became of each: fixed, rejected (rebutted), filed (parked) or open
  (`reads.reviewer_accuracy`, sd:11190). Its sources are the review receipts and `sd-ship adjudicate` records.
- `areas`: per local week (Monday first), the last `AREA_WEEKS`, the items delivered and the run and bound dollars
  spent in each of `AREAS`, by `_area`'s rule (`area_weeks`, sd:11194).
- `repeats` and `merges`: over the last `SHARE_DAYS`, the share of blocking review rounds that repeated a prior
  blocker (`repeat_blockers`) and of the lane repositories' merged pull requests a person merged, not the lane
  (`person_merged`, sd:12591). `/api/metrics/snapshot` answers `snapshot`, the shareable file the page saves.
- `usage.split`: with the `SPLIT_KEY` setting `on`, each bill's dollars in `usage`'s month as work, personal and
  unassigned, by `_area`'s rule (`bill_split`, sd:12604), read with `usage` in one transaction (`_month`) and kept
  with it; None while it is off. `usage.models`: that month's run dollars per reported model (sd:12593), read so too.
- `phases`: each bundle the lane delivered in the phases window, by workflow phase (`phases`, sd:11155): today since
  local midnight unless `?window=` names 7d or 30d.
- `controls`: the provider registry as `provider_controls.snapshot` reads it, with its `revision`, and per bill the
  one cap write the route takes (`_writes`, sd:3387).
- `range`: the page's range, `7d` or `6mo` (`RANGES`, pack sd:7208). With `6mo`, `ranged` holds the parts the range
  changes, read over the last six calendar months, this one to date (`_ranged`): `spend`, dollars by bill per month,
  one `usage.read` a month; `scorecard`, the providers' six months; `ci`, the gate runs since the first month began.
  The parts above stay as `7d` reads them, so the lamps and the rail badge do not move with the range.

`usage` and `numbers` take seconds (`SLOW`): the served dashboard keeps them in a snapshot, and each then carries
`observed`, when it was read, and `stale`, why its newest read failed (sd:4955). A stale month lights no lamp.

Each part is guarded on its own: one that raises is that part's `error`, and the others still answer. `unread` names
the design's panels no reader covers, with the reason, so the page shows them as unknown and never as empty.
Nothing here writes or reaches the network. The page's Cap and Configure post `controls.revision` to
`/api/metrics/cap` and `/api/metrics/providers`, whose library refuses it once the
registry, a bill's cap or the order policy changed since this read.
"""

from __future__ import annotations

import functools
import json
import math
import os
import re
import sqlite3
import statistics
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from sd_db import build, lane_rows, provider_controls, reads, registry, reporting, usage
from sd_db.errors import SdDbError
from sd_db.runner import ALONE
from sd_db.waste_reads import repo_fix_rounds
from sd_db.weekly import weekly_numbers

from . import pack_module, plugin_budget, waste_screen
from .queue_screen import READ_FAILURES
from .tasks_screen import is_scheduled
from .usage_screen import by_model

__all__ = ["BILL_NAME", "CI_DAYS", "GATE_CODES", "GATE_FAILED", "HEALTH_DAYS", "MONTHS", "RANGES", "REVIEWS_MAX", "PHASES", "PHASE_WINDOWS", "FIX_DAYS", "FIX_RATE_DAYS", "ATTENTION_DAYS", "COST_DAYS", "COST_PHASES", "SLOT_WAIT", "SLOW", "TREND_DAYS", "WINDOW",
           "AREAS", "AREA_WEEKS", "SHARE_DAYS", "SPLIT_KEY", "area_weeks", "bill_split", "by_model", "person_merged", "repeat_blockers", "snapshot", "delivery_costs", "document", "fix_rate", "flaky", "operator_attention", "health", "phases", "slow", "times"]

#: A bill name the cap write (`/api/metrics/cap`) accepts. The registry puts
#: no rule on a bill name (`registry.parse` takes every key of the `bills` mapping), so the bound is this route's own
#: and the services route's, character for character, 200 at most (#435's verification round). `_writes` offers a
#: write only for a name it matches, so no control posts one the write refuses. Moved here from the retired
#: Usage area (pack sd:7524).
BILL_NAME = r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}"

#: The vendor window the week lamps read: seven days, in minutes.
WINDOW = 10080

#: Days of spend the trend carries, ending today.
TREND_DAYS = 7

#: Days of lane runs CI health and the flaky heads read, ending now, at the page's default range, 7d.
CI_DAYS = TREND_DAYS

#: The page's live ranges (pack sd:7208): 7d, the default, and the last `MONTHS` calendar months, this one to date.
RANGES = ("7d", "6mo")
MONTHS = 6

#: A failed lane entry whose `reason` says sd-ship's gate refusal: prepare's "the repository gate failed …"
#: (`sd_ship_review`) or merge's "repo.ci is local and sd/local-gate is failure on …" (`sd_local_gate`). The lane keeps
#: the refusal's text; its `code` is mostly empty, so the codes count only when present.
GATE_FAILED = re.compile(r"\bthe repository gate failed\b|\bsd/local-gate is failure on\b")
GATE_CODES = frozenset({"gate_failed", "ci_not_passing"})
#: sd-ship's refusal when the gate's slot wait ran out (pack sd:7412). Before sd:13239 its text said the gate
#: failed, but no check ran, so the entry is no gate run; the lane puts such an entry back, and only a lane before it
#: failed one.
SLOT_WAIT = "gate_slot_wait"

#: An entry the gate passed: the lane merged it (merge refuses a failed `sd/local-gate`) or prepare cleared it.
PASSED = ("merged", "prepared")

FAILURES = (SdDbError, sqlite3.Error, OSError, ValueError)

#: The items `reviews` lists, costliest first (sd:10401); `total` says how many have a round.
REVIEWS_MAX = 200

#: Days of landings the post-merge fix rate reads, ending now, and the days after a landing a fix counts in (sd:11191).
FIX_RATE_DAYS = 30
FIX_DAYS = 7
#: A citation of an item, `sd:N` or `pack sd:N`, exactly: not `xsd:1`, and `sd:12` is not `sd:123`.
CITE = re.compile(r"(?<![\w:/-])sd:([0-9]+)(?![0-9])")
#: An item that says it fixes: the word, not a substring of `prefix`.
FIX_WORD = re.compile(r"\bfix(?:es|ed|ing)?\b", re.IGNORECASE)

#: Days of delivered pull requests the cost read takes (sd:11192), and its phases: the builder's own review records
#: no cost yet (sd:10400), so `review` is None, never a zero. `unpriced` counts what `usd` leaves out (sd:16709).
COST_DAYS = 30
COST_PHASES = ("build", "review", "fix", "lane")
FIGURES = ("tokens_in", "tokens_out", "usd", "unpriced")

#: Days of questions and rulings operator attention reads, ending now (sd:11193).
ATTENTION_DAYS = 30
#: The decision that answers a question, as Decisions and `sd task note --answers` write it.
ANSWERS = re.compile(r"\ARuling on note #([0-9]+): ")
#: A harness session id, alone or with its agent (`<session>:<agent>`): a lead or builder wrote the note. Any other
#: session is a person's: their user name, or `dashboard` for Decide.
AGENT = re.compile(r"\A[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?::.+)?\Z")
#: A decision that reverses a ruling names its note: Decide's `Reversed ruling #N`, or `reverses ... ruling #N`.
REVERSES = re.compile(r"\brevers(?:ed|es|ing)\b[^\n]*?\bruling #([0-9]+)\b", re.IGNORECASE)
#: Days of blocking findings reviewer accuracy reads, ending now (sd:11190).
ACCURACY_DAYS = 30

#: The parts that take seconds, which the served dashboard keeps in a `snapshot.Kept` (sd:4955).
SLOW = ("usage", "numbers")


def _stamp(now: str) -> datetime:
    return datetime.fromisoformat(now.replace("Z", "+00:00")).astimezone(timezone.utc)


def _guard(read):
    try:
        return read()
    except FAILURES as error:
        return {"error": f"{error.__class__.__name__}: {error}"}


def _attention(spend: dict, trend: dict) -> dict:
    """The rail badge (sd:3446): the lamps metrics.js can light, each week window at 75 % or more and the estimated
    spend rows. A flaky head lights Today's Lane lamp, not this badge (pack sd:7663). An unread usage is unknown: no lamp
    could be read."""
    from .v2.pages import attention

    if spend["error"] or spend.get("stale"):
        return {"state": "unknown", "n": 0, "what": "readings not read"}

    def level(used):
        number = isinstance(used, (int, float)) and not isinstance(used, bool)
        return "warning" if number and used >= 100 else "caution" if number and used >= 75 else ""

    window = trend.get("window")
    cells = [level(meter["used_percent"]) for meter in spend["meter"] if meter["window_minutes"] == window]
    return attention([*cells, "caution" if spend["bound"] else ""], {"caution": "readings past a threshold"})


def _trend(connection, today):
    since = today - timedelta(days=TREND_DAYS - 1)
    days = [(since + timedelta(days=n)).isoformat() for n in range(TREND_DAYS)]
    series = {}
    for row in reads.spend_days(connection, since=since.isoformat()):
        series.setdefault(row["provider"], {"provider": row["provider"], "points": []})["points"].append(
            [row["day"], row["usd"]])
    return {"error": "", "window": WINDOW, "days": days, "series": list(series.values())}


def _numbers(connection, now):
    return {"error": "", "until": now, "rows": [{"key": n.key, "label": n.label, "value": n.value, "unit": n.unit, "inputs": [list(i) for i in n.inputs]}
                                  for n in weekly_numbers(connection, now=now)]}


def _scorecard_rows(rows):
    return {"error": "", "rows": [{"provider": r.provider, "enabled": r.enabled, "reason": r.reason or "", "author_rank": r.author_rank,
                                   "reviewer_rank": r.reviewer_rank, "passes": r.passes, "blocking": r.blocking, "usd": r.usd,
                                   "usd_per_pass": r.usd_per_pass, "fallthrough": r.fallthrough} for r in rows]}


def _scorecard(connection, now):
    return _scorecard_rows(reads.scorecard(connection, now=now))


def _age(connection, now):
    # pack sd:6743: as Tasks, which the bars open, it counts no idea kind.
    rows = [row for row in reads.backlog_items(connection, now=now)
            if row["status"] != "done" and not is_scheduled(row) and row["kind"] not in reads.IDEA_KINDS]
    return {"error": "", "buckets": [{"key": b.key, "label": b.label, "lower": b.lower, "upper": b.upper, "ready_to_send": b.counts["ready_to_send"],
                                      "other": b.counts["other"]} for b in reads.age_histogram(rows, now=now)]}


def _failure(entry: dict) -> str:
    """What stopped a failed lane entry: `gate`, `review` (it stopped before the gate ran), `other`, or `unknown`."""
    reason = entry.get("reason")
    if entry.get("code") == SLOT_WAIT:
        return "other"
    if entry.get("code") in GATE_CODES or (isinstance(reason, str) and GATE_FAILED.search(reason)):
        return "gate"
    if not isinstance(reason, str) or not reason.strip():
        return "unknown"
    return "review" if re.search(r"\breview", reason) else "other"


def _ended(row) -> dict | None:
    """The body of a lane entry that passed or failed, None for one that has not ended or ran no gate (cancelled,
    skipped, handed back); ValueError for a body that is not a lane entry or names no end time."""
    entry = row.entry
    if entry is None or not isinstance(entry.get("repository"), str):
        raise ValueError(row.key)
    if entry.get("status") not in (*PASSED, "failed"):
        return None
    if not isinstance(entry.get("finished_at"), str):
        raise ValueError(row.key)
    _stamp(entry["finished_at"])
    return entry


def _written(row, since: str) -> bool:
    """The entry's row was written at or after `since`; a stamp that does not parse counts, since its age is unknown."""
    try:
        return _stamp(str(row.timestamp)) >= _stamp(since)
    except ValueError:
        return True


def _entries(connection, since: str) -> tuple[list[tuple[str, dict]], int]:
    """The lane entries that ended, oldest first, each with its end as `%Y-%m-%dT%H:%M:%SZ`, and the count of bodies that
    are not lane entries (`unreadable`) written since `since` (pack sd:7734): an older bad body is out of the range. One
    entry runs once: the lane queues a retry as a new entry."""
    ended, unreadable = [], 0
    for row in lane_rows.lane_rows(connection):
        try:
            entry = _ended(row)
        except ValueError:
            unreadable += _written(row, since)
            continue
        if entry:
            ended.append((_stamp(entry["finished_at"]).strftime("%Y-%m-%dT%H:%M:%SZ"), entry))
    ended.sort(key=lambda pair: pair[0])
    return ended, unreadable


def _ci(connection, now, since=None):
    """CI health from the lane's entries (sd:5473): the latest checkpoint of each, as `lane_rows.lane_rows` reads it.

    A run is an entry that ended in the range: passed (`PASSED`) or failed, the failure split by `_failure`. The rate is
    passed over gate runs, passed plus `gate`; a review stop or a conflict ran no gate. A body in the range that is not
    a lane entry is `unreadable`. The range is `CI_DAYS` ending now, or from `since`; `days` counts it in whole days. The flaky heads
    moved to Today's Needs you (`flaky`, pack sd:7663).
    """
    days = CI_DAYS if since is None else math.ceil((_stamp(now) - _stamp(since)).total_seconds() / 86400)
    since = since or (_stamp(now) - timedelta(days=CI_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ended, unreadable = _entries(connection, since)
    repos: dict[str, dict] = {}
    for at, entry in ended:
        if at < since:
            continue
        row = repos.setdefault(entry["repository"], {"repository": entry["repository"], "passed": 0, "gate": 0, "review": 0,
                                                     "other": 0, "unknown": 0, "newest": None, "newest_gate": None})
        if entry["status"] in PASSED:
            row["passed"] += 1
            continue
        kind = _failure(entry)
        row[kind] += 1
        said = {"item": entry.get("item"), "title": entry.get("title") or "", "at": at, "kind": kind,
                "step": entry.get("step") or "", "reason": str(entry.get("reason") or "")[:240]}
        row["newest"] = said
        if kind == "gate":
            row["newest_gate"] = said
    for row in repos.values():
        runs = row["passed"] + row["gate"]
        row["rate"] = row["passed"] / runs if runs else None
    return {"error": "", "days": days, "since": since, "unreadable": unreadable,
            "repos": sorted(repos.values(), key=lambda r: (-r["gate"], r["repository"]))}


def _run(at: str, entry: dict) -> dict:
    """One lane run as the flaky Fix brief names it: its entry id, end, status and prepare log with the log's host."""
    return {"entry": entry.get("id"), "at": at, "status": entry["status"], "log": entry.get("prepare_log") or "",
            "host": entry.get("log_host") or ""}


def flaky(connection, now: str) -> tuple[list[dict], int]:
    """The flaky heads of the last `CI_DAYS` (sd:5473), newest pass first, and the count of bodies that are not lane
    entries (`_entries`' `unreadable`); Today lists them (pack sd:7663) and says the count (pack sd:7706).

    A flaky head is one a gate failed at, and a later entry of the same repository passed at that same head: `head`, or
    `expected_head` where the failed entry names none, so a catch-up merge or a new commit is a new head. The pass falls
    in the range; the failures may be older. A read that fails raises: the caller says it, never an empty week.
    """
    since = (_stamp(now) - timedelta(days=CI_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    failed: dict[tuple, list] = {}
    found = {}
    ended, unreadable = _entries(connection, since)
    for at, entry in ended:
        head = entry.get("head") or entry.get("expected_head")
        if not isinstance(head, str):
            continue
        key = (entry["repository"], head)
        if entry["status"] == "failed" and _failure(entry) == "gate":
            failed.setdefault(key, []).append((at, entry))
        elif entry["status"] in PASSED and failed.get(key) and key not in found and at >= since:
            # pack sd:8113: each run's entry id and prepare log, for the Fix brief that names them.
            found[key] = {"repository": entry["repository"], "item": entry.get("item"), "title": entry.get("title") or "",
                          "head": head, "failed": [when for when, _ in failed[key]], "passed": at, "status": entry["status"],
                          "runs": [_run(when, run) for when, run in failed[key]], "pass_run": _run(at, entry)}
    return sorted(found.values(), key=lambda f: f["passed"], reverse=True), unreadable


#: The weekly KISS audit's window, with the window that ended a week ago beside it (pack sd:6744).
HEALTH_DAYS = 14

#: What names a failed suite in a gate refusal: sd-check's `shard <module>: 46s exit=1`, or a `make target <name>`.
SUITE = re.compile(r"\bshard ([\w./-]+): \S+ exit=[1-9]|\bmake target ([\w./-]+)")

#: A build run's reap detail opens with its id and step, then says why: `_reason` keeps the step and the why.
RUN_PREFIX = re.compile(r"^build run \w+ ended at step ")

#: What sets one reap reason apart from another of the same kind: a head or a count.
VARYING = re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b|\d+")


def _reason(detail: str | None, outcome: str) -> str:
    """A build run's reap reason, grouped: its step and the why's first clause, with heads and counts as N."""
    if not detail:
        return outcome
    step, _, why = RUN_PREFIX.sub("", detail).partition(": ") if RUN_PREFIX.match(detail) else ("", "", detail)
    why = re.split(r"[;:\n]", why, maxsplit=1)[0]
    return VARYING.sub("N", f"{step}: {why}" if step else why).strip()[:120]


def _health_window(entries: list[tuple[str, dict]], runs: list, since: str, until: str) -> dict:
    repos: dict[str, dict] = {}
    suites: Counter = Counter()
    lead: list[float] = []
    for at, entry in entries:
        if not since <= at <= until:
            continue
        row = repos.setdefault(entry["repository"], {"repository": entry["repository"], "entries": 0, "review": 0,
                                                     "gate": 0, "other": 0})
        row["entries"] += 1
        if entry["status"] in PASSED:
            if entry["status"] == "merged" and "enqueued" in entry:
                lead.append((_stamp(at) - entry["enqueued"]).total_seconds() / 60)
            continue
        kind = _failure(entry) if entry["status"] == "failed" else "other"
        row["review" if kind == "review" else "gate" if kind == "gate" else "other"] += 1
        if kind == "gate":
            named = {shard or target for shard, target in SUITE.findall(str(entry.get("reason") or ""))}
            suites.update((entry["repository"], name) for name in named or {"unnamed"})
    for row in repos.values():
        row["failed_percent"] = round(100 * (row["review"] + row["gate"] + row["other"]) / row["entries"])
    ended = [run for run in runs if run["outcome"] and since <= _stamp(run["updated_at"]).strftime("%Y-%m-%dT%H:%M:%SZ") <= until]
    lead.sort()
    return {
        "since": since, "until": until,
        "lane": sorted(repos.values(), key=lambda r: (-r["entries"], r["repository"])),
        "gate_suites": [{"repository": repo, "suite": name, "failures": count}
                        for (repo, name), count in suites.most_common(6)],
        "builds": {"done": sum(run["outcome"] == "done" for run in ended), "total": len(ended),
                   "reasons": [{"reason": reason, "runs": count} for reason, count in Counter(
                       _reason(run["detail"], run["outcome"]) for run in ended if run["outcome"] != "done").most_common()]},
        "lead_minutes": {"merged": len(lead), "median": round(statistics.median(lead)) if lead else None,
                         "p90": round(lead[math.ceil(0.9 * len(lead)) - 1]) if lead else None},
    }


def health(connection, *, now: str) -> dict:
    """The weekly KISS audit's four numbers (pack sd:6744), over `HEALTH_DAYS` ending now and ending a week ago.

    - `lane`: each repository's lane entries that ended, and how many failed, by class: `review`, `gate`, and `other`
      (a conflict, an uncommitted tree, a cancel, a skip or a hand-back), with the failed percent.
    - `gate_suites`: the six suites, each in its repository, that gate failures named most (`SUITE`); a refusal naming none is `unnamed`.
    - `builds`: build runs that ended, done over all, and the reap reasons of the rest (`_reason`).
    - `lead_minutes`: enqueue to merge, the median and p90 over merged entries.

    An entry that ran no lane step (pending, running) is not counted; a body that is not a lane entry, or whose
    `finished_at` or `enqueued_at` is no time, is `unreadable` (pack sd:7005). A build run counts in the window it
    ended in: its `updated_at`.
    """
    entries, unreadable = [], 0
    for row in reads.lane_entries(connection):
        try:
            entry = json.loads(row["body"]) if isinstance(row["body"], str) else None
            if not isinstance(entry, dict) or not isinstance(entry.get("repository"), str):
                raise ValueError(row["key"])
            if entry.get("status") in ("pending", "running", reads.LANE_TRIPPED, None):  # tripped: pack sd:13602
                continue
            finished = _stamp(entry["finished_at"]).strftime("%Y-%m-%dT%H:%M:%SZ")
            if entry["status"] == "merged" and isinstance(entry.get("enqueued_at"), str):
                entry = {**entry, "enqueued": _stamp(entry["enqueued_at"])}
            entries.append((finished, entry))
        except (ValueError, KeyError, TypeError, AttributeError):
            unreadable += 1
    runs = reads.build_runs(connection)
    stamp, day = _stamp(now), timedelta(days=1)

    def window(end):
        return _health_window(entries, runs, (end - HEALTH_DAYS * day).strftime("%Y-%m-%dT%H:%M:%SZ"),
                              end.strftime("%Y-%m-%dT%H:%M:%SZ"))
    return {"days": HEALTH_DAYS, "unreadable": unreadable, "now": window(stamp), "last_week": window(stamp - 7 * day)}


def _writes(name, spawned, held):
    """The cap write a bill takes, and why not when it takes none: `set`, `clear` or `""`.

    A bill a `start` entry is billed to takes no cap (`set_cap` refuses it with the registry's sentence), except the
    clear of a legacy row cap the merged view hides, the repair `set_cap(..., None)` makes. The write refuses a
    name outside `BILL_NAME`. Operations Usage's cap forms had the same rule; they retired in pack sd:7524.
    """
    if not re.fullmatch(BILL_NAME, name):
        return "", "its name is outside what the cap route accepts"
    if name in spawned and held.get(name) is not None:
        return "clear", f"the row holds a cap of ${held[name]:,.2f} that nothing enforces; clearing it is the one write this bill takes"
    if name in spawned:
        return "", "a 'start' entry is billed to it, so no cap can be set"
    return "set", ""


def _controls(connection):
    current = provider_controls.snapshot(connection)
    spawned = {entry.bill for entry in registry.read(connection=connection).providers.values() if entry.kind == "start"}
    held = {row["name"]: row["cap_usd_month"] for row in reads.cost_by_bill(connection)}
    bills = []
    for bill in current["bills"]:
        write, why = _writes(bill["name"], spawned, held)
        bills.append({**bill, "write": write, "why": why})
    return {"error": "", "revision": current["revision"], "orders": current["orders"], "warnings": current["warnings"], "bills": bills,
            "providers": [{key: entry[key] for key in ("name", "vendor", "enabled", "reason", "roles")} for entry in current["providers"]]}


def _months(today) -> list[str]:
    """The last `MONTHS` calendar months as `YYYY-MM`, oldest first, ending with today's."""
    at = today.year * 12 + today.month - 1
    return [f"{n // 12:04d}-{n % 12 + 1:02d}" for n in range(at - MONTHS + 1, at + 1)]


def _spend_months(connection, now, months):
    """Dollars by bill for each month, one `usage.read` a month, as `sd db usage --month` reads it.

    `unbilled` and `spent` are the read's own: the dollars on rows naming no listed bill, and every bill's with them
    (pack sd:7219). `rows` is whether the month has a run or bound row: a bill's burn point or `unbilled`, both the
    month's own. A month without either is no rows, not $0. The roles are not asked: they carry every open hold
    whatever its month (pack sd:7229).
    """
    found, bills = [], {}
    for month in months:
        read = usage.read(connection, month=month, now=now).document()
        for bill in read["bills"]:
            bills.setdefault(bill["name"], bill["cost_basis"])
        found.append({"month": month, "rows": read["unbilled"] is not None or any(bill["burn"] for bill in read["bills"]),
                      "spent": read["spent"], "unbilled": read["unbilled"],
                      "bills": {bill["name"]: bill["spent"] for bill in read["bills"]}})
    return {"error": "", "bills": [{"name": name, "cost_basis": basis} for name, basis in bills.items()], "months": found}


def _scorecard_months(connection, months):
    """The provider scorecard summed over the months, one `reads.scorecard` a month; state and ranks are the provider's now."""
    summed: dict = {}
    for month in months:
        for row in reads.scorecard(connection, now=f"{month}-01T00:00:00Z"):
            held = summed.get(row.provider)
            summed[row.provider] = row if held is None else replace(
                held, passes=held.passes + row.passes, blocking=held.blocking + row.blocking, usd=held.usd + row.usd,
                fallthrough=held.fallthrough + row.fallthrough)
    return _scorecard_rows(summed.values())


def times(connection, remote: str | None, now: float) -> dict:
    """One lane's last `sd_lane.TIMES_DAYS`: its median wait and gate time and its slowest entry (pack sd:6006).

    Read through the pack's own `sd_lane.lane_times` on the request's connection, from each entry's history rows. A
    read that failed, or a remote that names no GitHub repository, is `{"error": ...}`, never a quiet lane.
    """
    from sd_db.protection import github_slug

    found = github_slug(remote)
    if found is None:
        return {"error": "its remote names no GitHub repository, so it has no lane history"}
    try:
        read = pack_module("sd_lane").lane_times
    except (ImportError, AttributeError) as error:
        return {"error": f"the pack's sd_lane reads no lane times: {error}"}
    try:
        return read(connection, "/".join(found).lower(), now=now)
    except READ_FAILURES as error:
        return {"error": f"the lane times were not read: {type(error).__name__}: {error}"}


def _prs(connection, now) -> dict:
    """Pull-request waits (pack sd:7859): the totals on you and on reviewers and first PR to merge, then the same per
    repository with its pull requests, slowest first; repositories with the most wait first (sd:8084, note 48655).

    Read from each item's PR lane notes (`contributions.pr_waits`), all time: an open one counts to `now`. `to_merge`
    is the median of the merged ones, or None when none merged. Only the operator's pull requests count: authored,
    or asked to review by name (`contributions.operator_pull`, sd:8084). One not known either way, or an item whose
    metadata is malformed, is named in `unknown` and not counted. A pull request of the operator's with no item counts
    too, `approximate` (sd:8116); a `stale` one counts its span to its last reading and is not open.
    """
    from sd_db import contributions

    unknown: list[str] = []
    waits = contributions.pr_waits(connection, now=now, errors=unknown)
    unknown += [f"sd:{wait['item']}: no reading of its author and requested reviewers" for wait in waits if wait["mine"] is None]
    waits += [wait for wait in contributions.unlinked_pr_waits(connection, now=now) if wait["mine"]]
    keys = ("item", "title", "url", "open", "on", *WAITED, "to_merge", "approximate", "draft", "stale")
    groups: dict[str, list[dict]] = {}
    for wait in (wait for wait in waits if wait["mine"]):
        groups.setdefault("/".join(wait["url"].split("/")[3:5]).lower(), []).append(wait)
    repos = sorted(({"repo": repo, **_wait_totals(rows), "prs": [{key: wait[key] for key in keys} for wait in sorted(
        rows, key=lambda wait: (-sum(wait[key] for key in WAITED), wait["item"] or 0, wait["url"]))]}
        for repo, rows in groups.items()),
        key=lambda group: (-sum(group[key] for key in WAITED), group["repo"]))
    return {"error": "", **_wait_totals([wait for rows in groups.values() for wait in rows]), "unknown": unknown,
            "repos": repos}


#: The seconds of a PR wait by who it waited on; together, its whole wait (sd:15449).
WAITED = ("on_you", "on_reviewers", "on_checks")


def _wait_totals(waits: list[dict]) -> dict:
    merged = [wait["to_merge"] for wait in waits if wait["to_merge"] is not None]
    return {"items": len(waits), "open": sum(1 for wait in waits if wait["open"]),
            **{key: sum(wait[key] for wait in waits) for key in WAITED},
            "merged": len(merged), "to_merge": statistics.median(merged) if merged else None}


def _lanes(connection, now) -> dict:
    """Each managed repository's lane times (pack sd:7233), by folder name: the history is in the database, so a lane
    needs no checkout here."""
    from sd_db import repos

    clock = _stamp(now).timestamp()
    managed = sorted((row for row in repos.registered(connection) if row["managed"]), key=lambda row: row["path"])
    return {"error": "", "lanes": [{"repo": os.path.basename(os.path.expanduser(row["path"]).rstrip("/")),
                                    "path": os.path.expanduser(row["path"]),
                                    "times": times(connection, row["remote"], clock)} for row in managed]}


def _local_day(stamp: str | None) -> str | None:
    """`stamp`'s date in the machine's zone, YYYY-MM-DD; None for one that does not read."""
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).astimezone().date().isoformat()
    except ValueError:
        return None


def _reviews(connection) -> dict:
    """Each item's review rounds and cost (sd:10401), costliest first, then most rounds; the headline's `total`, `rounds`,
    `usd` and `unpriced`, the runs and passes `usd` leaves out (sd:16709), count every item, not the `REVIEWS_MAX` listed."""
    found = sorted(reads.review_costs(connection).values(), key=lambda row: (-(row["usd"] or 0), -row["rounds"], row["item"]))
    shown, unpriced = found[:REVIEWS_MAX], sum(row["unpriced"] for row in found)
    items = reads.items_by_ids(connection, [row["item"] for row in shown])
    done = [number for number, item in items.items() if item["status"] == "done"]
    # sd:11187: a done item's last status change is its done transition; its local date, in the machine's zone.
    finished = {item: _local_day(at) for item, at in reads.last_status_changes(connection, done).items()}
    return {"error": "", "total": len(found), "rounds": sum(row["rounds"] for row in found),
            "usd": reads.known_usd(round(sum(row["usd"] or 0 for row in found), 2), unpriced), "unpriced": unpriced, "items": [
        {**row, "finished": finished.get(row["item"]),
         "title": items[row["item"]]["title"] if row["item"] in items else "",
         "status": items[row["item"]]["status"] if row["item"] in items else "",
         "repo": os.path.basename((items[row["item"]]["repo"] or "").rstrip("/")) if row["item"] in items else ""}
        for row in shown]}


#: sd:11194: the weeks the area split reads, this one included, and its areas in column order.
AREA_WEEKS = 8
AREAS = ("work", "personal", "research")
AREA_RULE = ("An item's own area first, then its repo's area; "
             "an area whose plugin declares it of type work is work, research is itself, and the rest is personal.")


def _area(repo: str | None, kind: str, own: str | None, rules: list | None, types: dict[str, str]) -> str:
    """The area of an item for the area split (sd:11194), by `AREA_RULE`. An own area that is a realm id stands for
    that realm. `types` is `places.read_area_types` (sd:16132). `rules` None (no realm list read) skips the realm step.
    Which folders are an area's is the realm list's alone: no folder name is in the code (sd:11194 review)."""
    from .places import realm_of

    realm = own or realm_of(repo, "task" if kind == "report" else kind, rules)
    if types.get(realm or "") == "work":
        return "work"
    return "research" if realm == "research" else "personal"


def area_weeks(connection, *, now: str, zone=None) -> dict:
    """The area split (sd:11194): per local week, Monday first, the last `AREA_WEEKS` ending with `now`'s, the items
    delivered and the `run` and `bound` dollars spent (by when the cost row was written) in each area. An item is
    delivered as Today's Delivered table says (`today.delivered`: a delivery note with a commit, so a task sd-ship
    closes counts), in the week of its newest such note; else, as a publication, in its `shipped_at` week.
    A cost row is its build's item's area; one with no item is its own repo's, and one with neither is `unplaced`.
    A row with no dollar figure adds to `unknown` (`unplaced_unknown`), never to the dollars (sd:11368).
    A realm list that did not read is an error, as in `bill_split`: without it a work row would count as personal
    (sd:16485)."""
    from sd_db import today
    from sd_db.workflow import item_area

    from .places import read_area_types, realms

    local = _stamp(now).astimezone(zone)
    monday = local.date() - timedelta(days=local.weekday() + 7 * (AREA_WEEKS - 1))
    starts = [monday + timedelta(weeks=n) for n in range(AREA_WEEKS)]
    since = (datetime(monday.year, monday.month, monday.day, tzinfo=zone) if zone
             else datetime(monday.year, monday.month, monday.day).astimezone()).astimezone(timezone.utc)
    found = realms(connection)
    if found["state"] == "error":
        return {"error": f"the realm list did not read: {'; '.join(found['problems'])}"}
    rules, types = found["list"], read_area_types()  # read, or never set: then no realm, so Personal (sd:15785)
    hours = math.ceil((_stamp(now) - since).total_seconds() / 3600) + 24
    landed = {row["id"]: row["at"] for row in today.delivered(connection, now=now, hours=hours)}
    shipped, costs = reads.area_week_rows(connection, since.strftime("%Y-%m-%dT%H:%M:%SZ"), landed)
    weeks = {start: {"week": start.isoformat(),
                     "areas": {area: {"items": 0, "usd": 0.0, "unknown": 0} for area in AREAS},
                     "unplaced": 0.0, "unplaced_unknown": 0} for start in starts}

    def week_of(stamp):
        try:
            moment = _stamp(stamp) if isinstance(stamp, str) else None
        except ValueError:
            return None
        if moment is None or moment < since:
            return None
        day = moment.astimezone(zone).date()
        return weeks.get(day - timedelta(days=day.weekday()))

    for row in shipped:
        week = week_of(landed.get(row["id"]) or row["shipped_at"])
        if week is not None:
            week["areas"][_area(row["repo"], row["kind"], item_area(row), rules, types)]["items"] += 1
    for row in costs:
        week, usd = week_of(row["timestamp"]), row["usd"]
        if week is None:
            continue
        # sd:11368: a row with no dollars is counted as unknown, never summed as $0.
        known = not isinstance(usd, bool) and isinstance(usd, (int, float)) and math.isfinite(usd)
        if row["item"] is None and not row["cost_repo"]:
            if known:
                week["unplaced"] += usd
            else:
                week["unplaced_unknown"] += 1
            continue
        own = item_area(row) if row["item"] is not None else None
        repo = row["repo"] if row["item"] is not None else row["cost_repo"]
        cell = week["areas"][_area(repo, row["kind"] or "task", own, rules, types)]
        if known:
            cell["usd"] += usd
        else:
            cell["unknown"] += 1
    return {"error": "", "areas": list(AREAS), "weeks": list(weeks.values()), "rule": AREA_RULE,
            "realms": found["state"], "realms_problems": found["problems"]}


#: sd:12591: the days the repeat-blocker share, the person-merged share and the snapshot read, ending now.
SHARE_DAYS = 30


def _share(part: int, whole: int) -> float | None:
    return round(part / whole, 4) if whole else None


def repeat_blockers(connection, *, now: str) -> dict:
    """sd:12591: of the blocking review rounds in the last `SHARE_DAYS`, the share that raised a blocker an earlier
    round of the same review stream raised (`reads.repeat_blockers`)."""
    found = reads.repeat_blockers(connection, (_stamp(now) - timedelta(days=SHARE_DAYS)).isoformat(timespec="seconds"))
    return {"error": "", "days": SHARE_DAYS, "rounds": found["rounds"], "repeated": found["repeated"],
            "share": _share(found["repeated"], found["rounds"])}


def person_merged(connection, *, now: str) -> dict:
    """sd:12591: of the pull requests the shadow sync saw merged in the last `SHARE_DAYS` in a repository the lane
    serves, the share no merged lane entry names: a person merged it. A lane entry names one by its repository and
    branch, its train's pull request number, or the train branch it landed on, each matched exactly (repository
    without case). `unread` counts the lane bodies that are not lane entries. Both are read in one transaction."""
    since = (_stamp(now) - timedelta(days=SHARE_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    # One read transaction: a lane merge between the two reads would show its pull request merged and no entry
    # naming it, a person's merge (review of build/sd-4171).
    with usage._snapshot(connection):
        entries, pulls = reads.lane_entries(connection), reads.merged_pulls(connection, since)
    lanes, laned, unread = set(), set(), 0
    for row in entries:
        try:
            entry = json.loads(row["body"]) if isinstance(row["body"], str) else None
        except (ValueError, RecursionError):
            entry = None
        if not isinstance(entry, dict) or not isinstance(entry.get("repository"), str):
            unread += 1
            continue
        repo = entry["repository"].lower()
        lanes.add(repo)
        if entry.get("status") != "merged":
            continue
        for branch in (entry.get("branch"), entry.get("train_landed")):
            if isinstance(branch, str) and branch:
                laned.add((repo, "branch", branch))
        if (named := _pull(entry)) and named[1] == "pull":
            laned.add((repo, "pull", named[2]))
    merged = by_person = 0
    for row in pulls:
        repo = (row["repo"] or "").lower()
        if repo not in lanes:
            continue
        merged += 1
        by_person += not ((repo, "branch", row["branch"]) in laned or (repo, "pull", row["number"]) in laned)
    return {"error": "", "days": SHARE_DAYS, "merged": merged, "by_person": by_person,
            "share": _share(by_person, merged), "unread": unread}


def snapshot(connection, *, now: str) -> dict:
    """sd:12591: the shareable snapshot the page saves as a local file: the workflow's shares and counts and nothing
    that names a repository, item, pull request, person or path, so a personal repository cannot leak through it.
    Each part is guarded on its own. Nothing is posted or sent: the browser saves what this answers."""
    reviews = _guard(lambda: _reviews(connection))
    fixes = _guard(lambda: fix_rate(connection, now=now))
    return {
        "kind": "sd metrics snapshot", "read": now, "days": SHARE_DAYS,
        "repeat_blockers": _guard(lambda: repeat_blockers(connection, now=now)),
        "person_merged": _guard(lambda: person_merged(connection, now=now)),
        "review_rounds": {key: reviews.get(key) for key in ("error", "total", "rounds", "usd", "unpriced")},
        "fixed_after_merge": {key: fixes.get(key) for key in ("error", "landed", "fixed")},
    }


#: sd:12604: the setting row that splits each bill's month into work, personal and unassigned dollars, `on` or `off`;
#: unset is off, and the page is as before. Settings' Dashboard section offers it (`Page.settings`).
SPLIT_KEY = "dashboard.metrics_bill_split"
SPLIT_RULE = ("Work is an item or repo AREA_RULE places in work; personal is every other place it finds (personal "
              "and research); unassigned is a cost row with no item and no repo.")


def bill_split(connection, *, month: str) -> dict | None:
    """Each bill's month of `run` and `bound` dollars by `_area`'s rule, the one `area_weeks` uses (sd:12604):
    `work`, `personal` (every other area) and `unassigned` (a row with no item and no repo), which add up to the bill's
    `spent`; a row with no dollar figure adds nothing, as `spent` counts it. None while `SPLIT_KEY` is not `on`. A
    realm list that did not read is an error: without it no row could be work."""
    from sd_db import writes
    from sd_db.workflow import item_area

    from .places import read_area_types, realms

    if (writes.read_settings(connection, [SPLIT_KEY]).get(SPLIT_KEY) or "").strip() != "on":
        return None
    found = realms(connection)
    if found["state"] == "error":
        return {"error": f"the realm list did not read: {'; '.join(found['problems'])}", "bills": {}}
    rules, types = found["list"], read_area_types()  # read, or never set: then no realm, so Personal (sd:15785)
    bills: dict[str, dict] = {}
    for row in reads.bill_area_rows(connection, month):
        cell = bills.setdefault(row["bill"], {"work": 0.0, "personal": 0.0, "unassigned": 0.0})
        usd = row["usd"]
        if isinstance(usd, bool) or not isinstance(usd, (int, float)) or not math.isfinite(usd):
            continue
        if row["item"] is None and not row["cost_repo"]:
            cell["unassigned"] += usd
            continue
        own = item_area(row) if row["item"] is not None else None
        repo = row["repo"] if row["item"] is not None else row["cost_repo"]
        cell["work" if _area(repo, row["kind"] or "task", own, rules, types) == "work" else "personal"] += usd
    return {"error": "", "month": month, "rule": SPLIT_RULE, "realms": found["state"],
            "bills": {name: {key: round(value, 6) for key, value in cell.items()} for name, cell in bills.items()}}


#: The phases of a delivered bundle, in order (sd:11155): `review` holds `gate`, the lane prepares that failed in it.
PHASES = ("queue", "build", "review", "wait", "tripped", "prepare", "post")

#: The windows the phases view reads: today since local midnight, or the last 7 or 30 local days.
PHASE_WINDOWS = {"today": 1, "7d": 7, "30d": 30}

#: A build run's report note (`build_run`): the end of the build phase.
REPORT = re.compile(r"Build run ([0-9a-f]+) report:")
#: The `start_step` of a build run whose builder builds: a fresh claim, or a build a usage limit or loss resumed;
#: None is a run from before the step was kept. Any other step starts past the build.
BUILDS = (None, "claimed", "worktree", "building")
#: The notes `build` writes when it queues a build: queued, queued again by a person, or by the runner.
QUEUED = re.compile(rf"Build (?:{build.WAS} )?([0-9]+) queued(?: again)?(?: by |: )")  # or as before 054
LANDED = "Landed: merged at "
#: The landed note `sd_lane.land` writes: the merge commit's first 12 characters, then ", delivery pending" when
#: `sd-ship` merged and closed nothing yet (sd:9923). Matched at its start, exactly.
LANDED_NOTE = re.compile(r"Landed: merged at ([0-9a-f]{7,40})(, delivery pending)?(?![0-9a-z])")


def _since(now: str, window: str, zone) -> datetime:
    """Local midnight `PHASE_WINDOWS[window] - 1` days before `now`'s local day, in `zone`, or the machine's own zone,
    read for that day so a daylight-saving change inside the window does not move its start by an hour."""
    day = _stamp(now).astimezone(zone).date() - timedelta(days=PHASE_WINDOWS[window] - 1)
    midnight = datetime(day.year, day.month, day.day, tzinfo=zone) if zone else datetime(day.year, day.month, day.day).astimezone()
    return midnight.astimezone(timezone.utc)


def _span(start: float | None, end: float | None) -> float | None:
    """`end - start` in seconds, or None when an edge is missing or they run backwards: never an invented phase."""
    return None if start is None or end is None or end < start else end - start


def _seconds(stamp) -> float | None:
    try:
        return _stamp(stamp).timestamp() if isinstance(stamp, str) and stamp else None
    except ValueError:
        return None


def _spans(connection, key: str) -> list[tuple[float | None, float | None]]:
    """One lane entry's prepares from its history rows, oldest first: each claim's that prepared (`_claims`, then
    `sd_lane.prepare_spans`), and each a train ran for it while it was pending (`sd_lane.train_spans`, sd:11164).
    A speculative gate is no prepare here: it runs while the entry waits for its claim, and that time is lane wait.
    A train lead's prepare ends at the `step: train` row of the train that landed it; post-merge runs from there.
    A member's runs from its last train prepare, so it holds the train's later members and its merge."""
    rows = reads.lane_entry_steps(connection, key)
    if not rows:
        return []
    lane = pack_module("sd_lane")
    claimed = lane.prepare_spans(_claims(rows))
    spans = [(began, stopped) for _, began, stopped in lane.train_spans(rows)] + \
        (claimed[:-1] if _read_back(rows) else claimed)
    return sorted(spans, key=lambda span: (span[0] is None, span[0] or 0.0))


def _read_back(rows) -> bool:
    """Whether the entry's last claim only read a landed merge back, so it prepared nothing (sd:11164): its
    prepare answered merged (`reconciled`, which writes `step: merge` before the end: review of build/sd-2441),
    or it ended merged with no `step: merge` or `step: train` row of its own and a train landed the entry, as
    the merged row's `train` record says (`sd_lane.train_reconciled`) or an earlier claim's `step: train` row
    shows."""
    if not rows or rows[-1]["status"] != "merged":
        return False
    k = len(rows) - 1
    while k > 0 and rows[k - 1]["status"] == "running":
        k -= 1
    if k == len(rows) - 1:
        return False
    return bool(rows[-1]["reconciled"]) or not any(row["step"] in ("merge", "train") for row in rows[k:-1]) and (
        rows[-1]["train"] == "landed" or any(row["step"] == "train" for row in rows[:k]))


def _unhanded(connection, key: str, entry: dict) -> dict:
    """How the lane entry at `key` ended (`status`, `reason`, `code`): its own row, or for one Fix or a rebuild
    handed back to its builder (`build._hand_back` writes it `cancelled`, review of build/sd-2429), the row
    before that hand-back."""
    rows = reads.lane_entry_steps(connection, key) if entry.get("handed_back") else []
    return {name: rows[-2][name] for name in ("status", "reason", "code")} if len(rows) > 1 else entry


def _claims(rows) -> list:
    """`rows` less the `running` rows of each claim that prepared nothing, so `sd_lane.prepare_spans` reads no
    prepare in it. `sd_lane.run_entry` ends such a claim before `prepare_step`: one it skipped (`checkout_for`,
    a moved head), one that failed at `step: worktree`, and one put back on a checkout fault (`unknown_checkout`:
    the put-back row's `checkout_fault` is not the one the claim started with)."""
    kept, k = [], 0
    while k < len(rows):
        if rows[k]["status"] != "running":
            kept.append(rows[k])
            k += 1
            continue
        end = next((n for n in range(k + 1, len(rows)) if rows[n]["status"] != "running"), len(rows))
        last = rows[end] if end < len(rows) else None
        idle = last is not None and (
            last["status"] == "skipped" or (last["status"], last["step"]) == ("failed", "worktree")
            or last["status"] == "pending" and last["fault"] is not None and last["fault"] != rows[k]["fault"])
        if not idle:
            kept.extend(rows[k:end])
        k = end
    return kept


def _lane_by_item(connection) -> dict[int, list[tuple[str, dict]]]:
    """Each item's lane entries, every repository's, by the items each delivers (`reads.lane_delivered`); a body that
    is not a lane entry is skipped, as `reads.item_lane_entries` skips it."""
    found: dict[int, list[tuple[str, dict]]] = {}
    for row in reads.lane_entries(connection):
        try:
            entry = json.loads(row["body"]) if isinstance(row["body"], str) else None
        except ValueError:
            continue
        if isinstance(entry, dict) and isinstance(entry.get("id"), str) and isinstance(entry.get("closes"), (list, type(None))):
            for item in reads.lane_delivered(entry):
                if isinstance(item, int):
                    found.setdefault(item, []).append((row["key"], entry))
    return found


def _delivery(entries: dict[str, dict], landed: dict, *, pending: bool = False, claimed: bool = True) -> str | None:
    """The key of the lane entry a landed note reports, or None: the merged entry at the note's merge commit that
    delivers the note's item and has delivered (no `delivery_pending`, sd:9923; `pending` takes one that has not yet).
    Only a `deliver` claim delivers: an associate-only merge records a pull request and closes nothing (sd:3365);
    `claimed=False` takes either claim, to find the entry a note reports.
    The commit names it, not the time: an item may merge twice inside an hour, and a lead may enqueue by hand. A train
    lands several entries at one commit; the one that finished nearest the note is taken."""
    at = _seconds(landed["timestamp"])
    found = [(abs(finished - at) if (finished := _seconds(entry.get("finished_at"))) is not None and at is not None
              else math.inf, key)
             for key, entry in entries.items()
             if entry.get("status") == "merged" and (pending or not entry.get("delivery_pending"))
             and (not claimed or entry.get("claim") == "deliver")
             and isinstance(entry.get("merge_commit"), str) and entry["merge_commit"].startswith(landed["commit"])
             and landed["item"] in reads.lane_delivered(entry)]
    return min(found)[1] if found else None


def _delivered_before(entries, at: float) -> bool:
    """Whether one of an item's lane entries delivered it before `at`: merged with a `deliver` claim, not held for
    delivery (sd:9923), finished before `at`. The fix rate reads only its window's notes; this is the landing before."""
    return any(entry.get("status") == "merged" and entry.get("claim") == "deliver" and not entry.get("delivery_pending")
               and (finished := _seconds(entry.get("finished_at"))) is not None and finished < at for _, entry in entries)


def _landings(notes, lanes: dict[int, list[tuple[str, dict]]], since: float, now: float) -> list[dict]:
    """Each landing in `[since, now]`: a Landed note, and each train member no Landed note pairs with.

    The lane writes the Landed note only where it merged with a checkout; a train member the train's landing
    reconciled finishes merged with none (`sd_lane.train_reconciled`, review of build/sd-2429). Its landing is
    then its entry's merge, at its `finished_at`, on the entry's own item, as the note would have been. Any other
    merged entry with no note is not taken: the lane wrote it one, and one missing is no landing to guess."""
    found = []
    for row in notes:
        # LIKE ignores case and reads `_` loosely; the lane writes this exact opening.
        said = LANDED_NOTE.match(row["body"])
        if said is None or (_seconds(row["timestamp"]) or 0) > now:
            continue
        found.append({"item": row["item"], "timestamp": row["timestamp"], "commit": said.group(1),
                      "pending": said.group(2) is not None})
    entries = {key: entry for rows in lanes.values() for key, entry in rows}
    # The lane writes the same note for an associate-only merge (`sd_lane.land`): that landing delivered nothing.
    # Each note is matched against its own item's entries (`lanes`), the only ones `_delivery` can take: matched
    # against every entry, a note cost the whole lane map (review of build/sd-2459).
    keys = [_delivery(dict(lanes.get(landed["item"], ())), landed, pending=True, claimed=False) for landed in found]
    noted = set(keys)
    found = [landed for landed, key in zip(found, keys, strict=True)
             if key is None or _delivery(dict(lanes.get(landed["item"], ())), landed, pending=True) is not None]
    reconciled = pack_module("sd_lane").train_reconciled
    for key, entry in entries.items():
        at, commit = _seconds(entry.get("finished_at")), entry.get("merge_commit")
        if (key in noted or entry.get("status") != "merged" or not isinstance(entry.get("item"), int)
                or not isinstance(commit, str) or not commit or at is None or not since <= at <= now
                or entry.get("claim") != "deliver" or reconciled(entry) is None):
            continue
        found.append({"item": entry["item"], "timestamp": entry["finished_at"], "commit": commit[:12],
                      "pending": False})  # a reconciled member delivered: `train_reconciled` takes none held
    return found


def _total(spans) -> float | None:
    """The sum of `spans`, or None when any is None or there is none: a missing edge is never a zero."""
    spans = list(spans)
    return None if not spans or None in spans else sum(spans)


def _built(runs, reports: dict[str, float], queues: list[float], queued: float | None) -> list[tuple]:
    """Each build run's `(queued, created, ended)` epoch seconds, in run order (review of sd:11155): a bundle sent
    back to its builder queues and builds again. A run is queued at the newest queue note of its lead after the
    run before it was created; with no note, the first run at the lead's `queued_at` when that is not after it, and a
    later one at the run before it's release, where a loss or usage retry queues it again. A run that starts where a
    builder builds (`BUILDS`) ends at its first report, else its release. One that starts past the build (a retry
    that resumes at the review, a fix, the enqueue or the lane check) builds nothing: it ends where it starts, so
    its own work is review and fix, whatever it reports and whenever it is released. Any edge not on record is
    None."""
    out: list[tuple] = []
    for k, run in enumerate(runs):
        created = _seconds(run["created_at"])
        before = _seconds(runs[k - 1]["created_at"]) if k else None
        noted = [at for at in queues if created is not None and at <= created and (before is None or at > before)]
        fallback = (queued if queued is not None and created is not None and queued <= created else None) if not k \
            else _seconds(runs[k - 1]["released_at"])
        out.append((noted[-1] if noted else fallback, created,
                    reports.get(run["id"], _seconds(run["released_at"])) if run["start_step"] in BUILDS else created))
    return out


def _spent(rows, unpriced: int = 0) -> dict:
    return {"tokens_in": sum(row["tokens_in"] or 0 for row in rows), "tokens_out": sum(row["tokens_out"] or 0 for row in rows),
            "usd": sum(row["usd"] or 0.0 for row in rows), "unpriced": unpriced + sum(row["usd"] is None for row in rows)}


def _cost(rows: dict, runs, reports: dict[str, float], lane: dict | None) -> dict:
    """One delivery's cost by phase (sd:11192): a build run's cost rows up to its report are build, the rest and every
    row of a run that starts past the build (`BUILDS`) are fix; lane is its branch's ship review cost. A run with
    no report is build to its release. `review` is None: the builder's own review records no cost (sd:10400).
    `rows` is `reads.run_cost_rows`' answer, which holds these runs."""
    build, fix = [], []
    for run in runs:
        edge = reports.get(run["id"], _seconds(run["released_at"])) if run["start_step"] in BUILDS else None
        for row in rows.get(run["id"], ()):
            at = _seconds(row["timestamp"])
            built = run["start_step"] in BUILDS and (edge is None or at is None or at <= edge)
            (build if built else fix).append(row)
    phases = {"build": _spent(build), "review": None, "fix": _spent(fix), "lane": dict(lane) if lane else _spent((), 1)}
    for run in runs:  # No record is unknown, not free: a run with no cost row, as above a lane with no receipt.
        if not rows.get(run["id"]):
            phases["build" if run["start_step"] in BUILDS else "fix"]["unpriced"] += 1
    return {"phases": phases, **{name: sum(phase[name] for phase in phases.values() if phase) for name in FIGURES}}


def _merge(entry: dict) -> tuple:
    """What names one merged pull request, on a lane entry as on its ship receipt (`reads.lane_passes_by_merge`)."""
    return entry.get("repository"), entry.get("branch"), entry.get("merge_commit")


def _pull(entry: dict) -> tuple | None:
    """What names one merged pull request across a train (sd:11387): the train's pull request number, which the
    claimed entry keeps in `train_landing` and each joined member in `train`; each member's merge commit is its
    own join commit, so the commit names only an entry that merged alone. None when the entry holds neither."""
    for train in (entry.get("train_landing"), entry.get("train")):
        if (isinstance(train, dict) and train.get("status") in ("merged", "landed")
                and type(train.get("pull")) is int and train["pull"] > 0):
            return entry.get("repository"), "pull", train["pull"]
    # A runner stop after GitHub merged the train leaves each member only the train's branch (`sd_lane.TRAIN_LANDED`).
    if isinstance(branch := entry.get("train_landed"), str) and branch:
        return entry.get("repository"), "train", branch
    commit = entry.get("merge_commit")
    return (entry.get("repository"), commit) if isinstance(commit, str) and commit else None


def _bundle(connection, bundle, landed, lanes, reviews: dict[str, int], costs: dict[tuple, dict], spent: dict) -> dict | None:
    """One delivered bundle's phases (sd:11155), from what is stored: the lead build's `queued_at` and queue notes,
    its build runs' `created_at`, `released_at` and report notes (`_built`), its items' lane entries with their history rows, and the landed note.

    Each fact is the bundle's only by a stored identity, never by item and time alone. The members are the lead and
    the members still in the bundle: one a subset retry cancelled out of it (`runner.ALONE`) keeps its row for history
    and is no part of this delivery, nor are its lane entries. The merged entry is the one the landed note's merge
    commit names (`_delivery`); a pending landed note with no delivered entry is None, no row. Review and fix ends at
    that entry's enqueue; each other entry of the lead item on its branch enqueued inside review and fix is a lane round. `gated` is
    the whole prepares of the rounds that reached the gate (`_failure` is `gate`): a full-gate round, its provider
    review included, since the store keeps no gate-only time; of a round claimed more than once, only the
    claim that failed the gate. The items are the members the merged entry delivers."""
    lead = bundle["lead"]
    members = [row["item"] for row in bundle["members"]
               if row["item"] == lead["item"] or not (row["result"] or "").startswith(ALONE)]
    items = members
    landed_at = _seconds(landed["timestamp"])
    runs = [run for run in bundle["runs"] if (at := _seconds(run["created_at"])) is not None
            and landed_at is not None and at <= landed_at]
    idents = {run["id"] for run in runs}
    reports: dict[str, float] = {}
    for note in reads.notes_opening(connection, "Build run ", items=items):
        found, at = REPORT.match(note["body"]), _seconds(note["timestamp"])
        if found and found.group(1) in idents and at is not None and at <= (landed_at or 0):
            reports.setdefault(found.group(1), at)
    queues = [at for note in reads.notes_opening(connection, "Build ", items=[lead["item"]])
              if (found := QUEUED.match(note["body"])) and found.group(1) == str(lead["id"])
              and (at := _seconds(note["timestamp"])) is not None]
    entries = {key: entry for item in items for key, entry in lanes.get(item, ())}
    merged = _delivery(entries, landed)
    if merged is None and landed["pending"]:
        return None
    if merged:
        delivered = reads.lane_delivered(entries[merged])
        items = [item for item in members if item in delivered] or members[:1]
    enqueued = _seconds(entries[merged].get("enqueued_at")) if merged else None
    # A run started after the merged entry's enqueue (one that checks the lane's result) is no phase before it.
    runs = [run for run in runs if enqueued is None or (_seconds(run["created_at"]) or 0) <= enqueued]
    built = _built(runs, reports, queues, _seconds(lead["queued_at"]))
    report = built[0][2] if built else None
    spans = _spans(connection, merged) if merged else []
    whole = [(began, stopped) for began, stopped in spans if began is not None and stopped is not None]
    complete = bool(spans) and len(whole) == len(spans)
    gated, prepares = 0.0, len(spans)
    prepared = sum(stopped - began for began, stopped in whole) if complete else None
    if report is not None and enqueued is not None:
        for key, entry in entries.items():
            at = _seconds(entry.get("enqueued_at"))
            if (key == merged or at is None or not report <= at < enqueued or entry.get("item") != members[0]
                    or entry.get("branch") != entries[merged].get("branch")):
                continue  # a member's own entry, or another run's branch, is its own lane round, not the bundle's
            earlier = _spans(connection, key)
            prepares += len(earlier)
            ended = _unhanded(connection, key, entry)
            if ended.get("status") != "failed" or _failure(ended) != "gate":
                continue  # a round the review or a conflict stopped never reached the gate: a review-only round
            # Only the claim that ended the entry failed its gate: an earlier claim put back pending (a gate
            # slot wait, a hub fault, a retryable refusal) ran no failed gate (review of build/sd-2429).
            gated += sum(max(0.0, min(stopped, enqueued) - max(began, report)) for began, stopped in earlier[-1:]
                        if began is not None and stopped is not None)
    tripped = _span(*(_seconds(trip.get(edge)) for edge in ("tripped_at", "released_at"))) if merged and isinstance(trip := entries[merged].get("released_trip"), dict) else 0.0 if merged else None  # the breaker's hold, no lane wait (sd:14254); shortcut: the last trip only
    phases = {"queue": _total(_span(queued, created) for queued, created, _ in built),
              "build": _total(_span(created, ended) for _, created, ended in built),
              # Review and fix: from each run's end to the next run's queue, the last to the merged entry's enqueue.
              "review": _total(_span(built[k][2], built[k + 1][0] if k + 1 < len(built) else enqueued)
                               for k in range(len(built))),
              # Lane wait: from the enqueue to the last prepare's end, less the prepares and the trip (a second claim's wait counts, build/sd-2429).
              "wait": _span(tripped or 0.0, _span(prepared, _span(enqueued, whole[-1][1] if complete else None))),
              "tripped": tripped, "prepare": prepared,
              "post": _span(whole[-1][1] if complete else None, landed_at)}
    review = phases["review"]
    titles = reads.items_by_ids(connection, items)
    # This delivery's rounds: its own runs and its branch's lane reviews, not the item's other builds'.
    counted = {**reads.bundle_rounds(connection, lead["id"], [run["id"] for run in runs]),
               "lane": reviews.get(tuple(entries[merged].get(field) for field in ("repository", "branch", "merge_commit")), 0)
               if merged else 0}
    return {"lead": items[0], "items": [{"item": item, "title": titles[item]["title"] if item in titles else ""}
                                        for item in items],
            "repo": os.path.basename((lead["repo"] or "").rstrip("/")), "landed": landed["timestamp"],
            "phases": phases, "gated": None if review is None else min(gated, review),
            # From the first run's queue, or the run itself when that queue is not on record.
            "total": _span(built[0][0] if built and built[0][0] is not None else built[0][1] if built else None,
                           landed_at),
            "rounds": counted,
            "cost": _cost(spent, runs, reports, costs.get(_merge(entries[merged])) if merged else None),
            "pull": _pull(entries[merged]) if merged else None,
            "prepares": prepares}


def phases(connection, *, now: str, window: str = "today", zone=None, passes=None) -> dict:
    """Where the workflow spent time for each bundle the lane delivered in `window` (sd:11155), one row per bundle.

    A bundle is delivered when a "Landed: merged at" note on one of its items falls in the window, or a train
    member no such note pairs with finished in it (`_landings`); it counts once,
    under its lead. Its phases (`PHASES`) sum over the bundle's build runs: queue (each run's queue to its start),
    build (each run's start to its report; none for a run that starts past the build, `BUILDS`), review and fix
    (each report to the next run's queue, the last to the
    merged lane entry's enqueue; `gated` is the whole prepare of each full-gate lane round's failing claim), lane wait (to
    that entry's first prepare), prepare (its prepares) and post-merge (to the landed note). A missing or backwards edge is
    None, never a guess; an enqueue, report or prepare after the landing is not this delivery's. `median` is each
    phase's median over the rows that have it, `share` each phase's part of all the time the rows record,
    `unbuilt` counts landed items no build run delivered, and `pending` the bundles merged with their delivery pending. All of it is read from rows already stored.
    """
    if window not in PHASE_WINDOWS:
        raise ValueError(f"{window!r} is not a phases window: {', '.join(PHASE_WINDOWS)}")
    since = _since(now, window, zone)
    landings = reads.notes_opening(connection, LANDED, since=since.strftime("%Y-%m-%dT%H:%M:%S"))
    leads: dict[int, list[dict]] = {}
    unbuilt = 0
    # Each delivered lane entry no build run made, by its key: a hand-built pull request (sd:11192 review).
    hand: dict[str, dict] = {}
    lanes = _lane_by_item(connection)
    for landed in _landings(landings, lanes, since.timestamp(), _stamp(now).timestamp()):
        # The merged entry's branch names the build run that made it, so its bundle (lane review of
        # build/sd-2429): a later build of the item, cancelled or never built, did not deliver it.
        entries = dict(lanes.get(landed["item"], ()))
        key = _delivery(entries, landed, pending=True)
        branch = entries[key].get("branch") if key else None
        found = reads.build_on(connection, landed["item"], branch) if isinstance(branch, str) else None
        # A member a subset retry cancelled out of its bundle landed on its own: no build run delivered it.
        if found is None or found["parent"] and (found["result"] or "").startswith(ALONE):
            # A pending note is a landed item only once its entry delivered.
            unbuilt += not landed["pending"] or _delivery(entries, landed) is not None
            if (delivered := _delivery(entries, landed)) is not None:
                hand.setdefault(delivered, {"item": landed["item"], "merge": _merge(entries[delivered]),
                                            "pull": _pull(entries[delivered]), "landed": landed["timestamp"]})
            continue
        leads.setdefault(found["parent"] or found["id"], []).append(landed)
    rows, pending = [], 0
    # `passes` is a render's one read of the ship receipts (`document`, sd:15852); without it, this call's own.
    reviews, costs = (passes or (lambda: reads.lane_passes_by_merge(connection)))() if leads else ({}, {})
    bundles = [(reads.build_bundle(connection, ident), landings_) for ident, landings_ in leads.items()]
    # One read of the cost rows for every bundle's runs: a read per bundle walked the cost table each time (sd:15865).
    spent = reads.run_cost_rows(connection, sorted({run["id"] for lead, _ in bundles if lead is not None for run in lead["runs"]}))
    for lead, landings_ in bundles:
        # The bundle's first landing that delivered; one whose delivery is still pending is counted apart.
        found = next((row for row in (_bundle(connection, lead, landed, lanes, reviews, costs, spent) for landed in landings_)
                      if row is not None), None) if lead is not None else None
        if found is not None:
            rows.append(found)
        elif lead is not None:
            pending += 1
    rows.sort(key=lambda row: -sum(v for v in row["phases"].values() if v is not None))
    recorded = {phase: sum(row["phases"][phase] or 0 for row in rows) for phase in PHASES}
    whole = sum(recorded.values())
    totals = [row["total"] for row in rows if row["total"] is not None]
    return {"error": "", "window": window, "since": since.strftime("%Y-%m-%dT%H:%M:%SZ"), "rows": rows,
            "median": {phase: statistics.median(found) if (found := [row["phases"][phase] for row in rows
                                                                      if row["phases"][phase] is not None]) else None
                       for phase in PHASES},
            "median_gated": statistics.median(gates) if (gates := [row["gated"] for row in rows if row["gated"] is not None])
            else None,
            "median_total": statistics.median(totals) if totals else None,
            "share": {phase: recorded[phase] / whole if whole else None for phase in PHASES},
            "gated_share": sum(row["gated"] or 0 for row in rows) / whole if whole else None,
            "unbuilt": unbuilt, "pending": pending, "hand": list(hand.values())}


def fix_rate(connection, *, now: str) -> dict:
    """Per repository, the items first delivered in the last `FIX_RATE_DAYS` and how many a follow-up fix cited within
    `FIX_DAYS` of that landing (sd:11191): a later item created in that span whose title, body or ref cites `sd:N`
    exactly (`CITE`) and says it fixes (`FIX_WORD`), or a second landing of the item at another merge commit (a fix
    pull request carrying its `Closes:` trailer). `weeks` is the same per week of landing, Monday first, UTC. An
    item landed in the last `FIX_DAYS` has not had its whole span yet; it counts with what it has.

    Only the window's Landed notes are read, as `phases` reads its own: every note ever, matched against the lane
    entries, was about 4,700 on the hub. An item a lane entry delivered before the window (`_delivered_before`)
    landed before it, so a later merge inside the window is no new landing."""
    end = _stamp(now)
    start, within = (end - timedelta(days=FIX_RATE_DAYS)).timestamp(), FIX_DAYS * 86400
    first: dict[int, tuple[float, str]] = {}
    fixed: set[int] = set()
    lanes = _lane_by_item(connection)
    # Only a landing that delivered (`_delivery`): an associate-only merge writes the same note and delivers nothing,
    # and a train member the train's landing reconciled delivered with no note (`_landings`). The lane notes the
    # entry's own item alone (`sd_lane.land_note`), so each item the entry closes lands with it (`lane_delivered`).
    found = []
    since = datetime.fromtimestamp(start, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    for landed in _landings(reads.notes_opening(connection, LANDED, since=since), lanes, start, end.timestamp()):
        entries = dict(lanes.get(landed["item"], ()))
        if (at := _seconds(landed["timestamp"])) is None or (key := _delivery(entries, landed)) is None:
            continue
        found += [(at, item, landed["commit"]) for item in reads.lane_delivered(entries[key]) if isinstance(item, int)]
    for at, item, commit in sorted(found, key=lambda landing: landing[0]):
        if item not in first:
            first[item] = (at, commit)
        elif not (commit.startswith(first[item][1]) or first[item][1].startswith(commit)) and at - first[item][0] <= within:
            fixed.add(item)
    landed = {item: at for item, (at, _) in first.items()
              if at >= start and not _delivered_before(lanes.get(item, ()), start)}
    for row in reads.items_created_since(connection, datetime.fromtimestamp(start, timezone.utc).isoformat(timespec="seconds")):
        text = "\n".join(str(row[name] or "") for name in ("title", "body", "external_id"))
        at = _seconds(row["created_at"])
        if at is None or not FIX_WORD.search(text):
            continue
        for cited in {int(found) for found in CITE.findall(text)} - {row["id"]}:
            if cited in landed and landed[cited] < at <= landed[cited] + within:
                fixed.add(cited)
    repos: dict[str, list[int]] = {}
    weeks: dict[str, list[int]] = {}
    known = reads.items_by_ids(connection, landed)
    for item, at in landed.items():
        repo = os.path.basename((known[item]["repo"] or "").rstrip("/")) if item in known else ""
        day = datetime.fromtimestamp(at, timezone.utc).date()
        for key, into in ((repo or "(no repo)", repos), ((day - timedelta(days=day.weekday())).isoformat(), weeks)):
            counts = into.setdefault(key, [0, 0])
            counts[0] += 1
            counts[1] += item in fixed

    def rows(found: dict[str, list[int]], name: str) -> list[dict]:
        return [{name: key, "landed": n, "fixed": k, "share": k / n} for key, (n, k) in found.items()]

    total = len(landed)
    hit = sum(item in fixed for item in landed)
    return {"error": "", "days": FIX_RATE_DAYS, "within": FIX_DAYS, "landed": total, "fixed": hit,
            "share": hit / total if total else None,
            "repos": sorted(rows(repos, "repo"), key=lambda row: (-row["share"], -row["landed"], row["repo"])),
            "weeks": sorted(rows(weeks, "week"), key=lambda row: row["week"])}


def _p90(values: list[float]) -> float:
    """The nearest-rank 90th percentile: the value 90 % of the others do not pass."""
    ordered = sorted(values)
    return ordered[math.ceil(0.9 * len(ordered)) - 1]


def delivery_costs(connection, *, now: str, zone=None, delivered: dict | None = None, passes=None) -> dict:
    """Per repository, what each pull request the lane delivered in the last `COST_DAYS` cost (sd:11192): the
    bundles `phases` reads over `30d` (or `delivered`, that read already made), one per pull request. `median` and
    `p90` of each one's USD, its tokens, and per phase (`COST_PHASES`) the sum, which adds up to `usd`, and the
    median; `review` is None until the builder's review records a cost. A pull request no build run made (`hand`,
    counted in `hand`) costs its lane review alone, its build and fix None. A train lands several bundles as one
    pull request (sd:11387): their costs add up to one sample, keyed by the merged pull request (`_pull`). One no
    record prices is no sample; `unpriced` counts those not priced in whole, in all and per phase (sd:16709)."""
    passes = passes or functools.cache(lambda: reads.lane_passes_by_merge(connection))
    found = delivered if delivered is not None else phases(connection, now=now, window=f"{COST_DAYS}d", zone=zone,
                                                          passes=passes)
    by_repo: dict[str, list[dict]] = {}
    pulls: dict[tuple, dict] = {}

    def add(repo: str, pull, cost: dict) -> None:
        held = pulls.get(pull) if pull is not None else None
        if held is None:
            cost = {**cost, "phases": dict(cost["phases"])}
            by_repo.setdefault(repo, []).append(cost)
            if pull is not None:
                pulls[pull] = cost
            return
        for name in FIGURES:
            held[name] += cost[name]
        for phase, spent in cost["phases"].items():
            if spent is not None:
                was = held["phases"].get(phase)
                held["phases"][phase] = dict(spent) if was is None else {name: was[name] + spent[name] for name in FIGURES}
        held["hand"] = bool(held.get("hand")) and bool(cost.get("hand"))  # hand only when no member was built

    for row in found["rows"]:
        add(row["repo"] or "(no repo)", row.get("pull"), row["cost"])
    # A pull request no build run made (hand-built) still delivered: its lane review is the one cost on record, and
    # its build and fix are None, not zero.
    lane = passes()[1] if found["hand"] else {}
    known = reads.items_by_ids(connection, [row["item"] for row in found["hand"]])
    for row in found["hand"]:
        spent = lane.get(row["merge"]) or _spent((), 1)
        repo = os.path.basename((known[row["item"]]["repo"] or "").rstrip("/")) if row["item"] in known else ""
        add(repo or "(no repo)", row.get("pull"),
            {"phases": {"build": None, "review": None, "fix": None, "lane": dict(spent)}, "hand": True, **spent})

    def over(costs: list[dict], figure) -> float | None:
        usd = [each for cost in costs if (each := reads.known_usd(cost["usd"], cost["unpriced"])) is not None]
        return figure(usd) if usd else None

    def total(costs: list[dict]) -> float | None:
        return reads.known_usd(sum(cost["usd"] for cost in costs), sum(cost["unpriced"] for cost in costs)) if costs else None

    def summary(costs: list[dict]) -> dict:
        split = {phase: [cost["phases"][phase] for cost in costs if cost["phases"][phase] is not None] for phase in COST_PHASES}
        return {"prs": len(costs), "hand": sum(bool(cost.get("hand")) for cost in costs),
                "median": over(costs, statistics.median), "p90": over(costs, _p90), "usd": total(costs),
                "unpriced": {name: sum(cost["unpriced"] > 0 for cost in held) for name, held in {"prs": costs, **split}.items()},
                "tokens_in": sum(cost["tokens_in"] for cost in costs),
                "tokens_out": sum(cost["tokens_out"] for cost in costs),
                "phases": {phase: total(held) for phase, held in split.items()},
                "medians": {phase: over(held, statistics.median) for phase, held in split.items()}}

    every = [cost for costs in by_repo.values() for cost in costs]
    return {"error": "", "days": COST_DAYS, "all": summary(every) if every else None,
            "repos": sorted(({"repo": repo, **summary(costs)} for repo, costs in by_repo.items()),
                            key=lambda row: (-(row["median"] or 0), row["repo"]))}


def operator_attention(connection, *, now: str, zone=None) -> dict:
    """How much the workflow asked of the operator per local day (sd:11193), over the last `ATTENTION_DAYS`.

    `questions`: `question` notes filed that day. `hours`: the median time from each to the first decision on its
    item that answers it (`Ruling on note #N:`), None while none is answered. `rulings`: decisions a lead or builder
    session wrote that day (`AGENT`), not answering a question; `reversed`: those a later decision a person wrote
    (any session not `AGENT`) on the same item reverses by its note id (`REVERSES`). `by` (sd:14378): `answered`
    and `hours` per answerer, by the writing session alone (sd:15044): `dashboard`; `agent`, its id as `session`
    or a batch's `harness_session`, a relayed operator answer included; else `session`."""
    start = (end := _stamp(now)) - timedelta(days=ATTENTION_DAYS)
    rows = reads.asks_and_rulings(connection, start.isoformat(timespec="seconds"))
    answered: dict[tuple[int, int], tuple[float, str]] = {}
    reversed_ = set[tuple[int, int]]()
    for row in rows:
        at, body = _seconds(row["timestamp"]), row["body"] or ""
        if row["kind"] != "decision" or at is None:
            continue
        if (asked := ANSWERS.match(body)) and (key := (row["item"], int(asked[1]))) not in answered:
            agent = any(AGENT.match(row[name] or "") for name in ("session", "harness_session"))
            answered[key] = (at, "dashboard" if row["session"] == "dashboard" else "agent" if agent else "session")
        if not AGENT.match(row["session"] or ""):
            reversed_.update((row["item"], int(found)) for found in REVERSES.findall(body) if int(found) < row["id"])
    days: dict[str, dict] = {}
    by: dict[str, list[float]] = {"dashboard": [], "session": [], "agent": []}
    for row in rows:
        at, body = _seconds(row["timestamp"]), row["body"] or ""
        if at is None or not start.timestamp() <= at <= end.timestamp():
            continue
        day = days.setdefault(datetime.fromtimestamp(at, timezone.utc).astimezone(zone).date().isoformat(),
                              {"questions": 0, "waits": [], "rulings": 0, "reversed": 0})
        if row["kind"] == "question":
            day["questions"] += 1
            # The answer is on the question's own item: a ruling naming another item's note answers nothing here.
            if (answer := answered.get((row["item"], row["id"]))) is not None and answer[0] >= at:
                day["waits"].append((answer[0] - at) / 3600)
                by[answer[1]].append((answer[0] - at) / 3600)
        elif row["kind"] == "decision" and AGENT.match(row["session"] or "") and not ANSWERS.match(body):
            day["rulings"] += 1
            day["reversed"] += (row["item"], row["id"]) in reversed_
    waits = [wait for held in by.values() for wait in held]
    lead, reversed_lead = (sum(day[key] for day in days.values()) for key in ("rulings", "reversed"))
    return {"error": "", "days": ATTENTION_DAYS,
            "questions": sum(day["questions"] for day in days.values()),
            "hours": statistics.median(waits) if waits else None, "answered": len(waits),
            "by": {who: {"answered": len(held), "hours": statistics.median(held) if held else None} for who, held in by.items()},
            "rulings": lead, "reversed": reversed_lead, "share": reversed_lead / lead if lead else None,
            "per_day": [{"day": key, "questions": day["questions"], "rulings": day["rulings"], "reversed": day["reversed"],
                         "hours": statistics.median(day["waits"]) if day["waits"] else None}
                        for key, day in sorted(days.items())]}


def _ranged(connection, now, today):
    """The parts the 6mo range changes, each guarded on its own (pack sd:7208)."""
    months = _months(today)
    since = f"{months[0]}-01T00:00:00Z"
    return {"months": months, "since": since,
            "spend": _guard(lambda: _spend_months(connection, now, months)),
            "scorecard": _guard(lambda: _scorecard_months(connection, months)),
            "ci": _guard(lambda: _ci(connection, now, since=since))}


def _meter(connection, now: str) -> list[dict]:
    """Budget used and the week lamps (sd:13866): each `usage:<provider>` heartbeat's windows, the newest row per
    provider, in the shape a `meter` cost row had; claude's is its active cswap account's seven days. A reading not
    ok, one over the Usage strip's age or with no time of its own, and a window whose length or share is not a
    number, carry nothing (system sd:13554 retires the meter rows)."""
    from . import usage_screen as strip

    found = []
    for name, (_, body) in usage.newest_heartbeats(connection, strip.USAGE_PREFIX).items():
        if not isinstance(body, dict) or body.get("status") != "ok":
            continue
        read_at = strip._utc(body.get("read_at"))
        listed, accounts = (value if isinstance(value, list) else [] for value in (body.get("windows"), body.get("accounts")))
        windows = [({"window_minutes": WINDOW, "used_percent": account.get("pct")},
                    strip._utc(account.get("fetchedAt")))
                   for account in accounts if isinstance(account, dict) and account.get("active") is True
                   and strip._number(account.get("pct")) is not None][:1]
        # sd:16424: claude's listed seven days are its active account's again, so the account's stand for both.
        windows += [(window, read_at) for window in listed if isinstance(window, dict)
                    and not (windows and window.get("window_minutes") == WINDOW)]
        for window, at in windows:
            minutes, used = window.get("window_minutes"), strip._number(window.get("used_percent"))
            read, clock = strip._when(at), strip._when(now)
            if read is None or clock is None or strip._stale(strip._age(read, clock), strip.USAGE_STALE_MINUTES):
                continue
            if type(minutes) is int and minutes > 0 and used is not None:
                found.append({"provider": name, "bill": None, "window_minutes": minutes, "used_percent": used,
                              "name": strip._text(window.get("name")), "timestamp": at})
    return sorted(found, key=lambda row: (row["provider"], row["window_minutes"]))


def _month(connection, month: str | None, now: str) -> dict:
    """`month`'s usage read, its bill split (`bill_split`, sd:12604) and its run spend by model (`by_model`,
    sd:12593) in one read transaction, so each is of the very rows `spent` sums: a kept snapshot holds all three from
    one moment, never a live read beside a cached total (reviews of build/sd-4171 and build/sd-3963). The split and
    the models are each guarded on their own: a failure is that part's `error` alone."""
    with usage._snapshot(connection):
        read = usage.read(connection, month=month, now=now).document()
        split = _guard(lambda: bill_split(connection, month=reads.month_of(month, now=now)))
        models = _guard(lambda: by_model(connection, month=reads.month_of(month, now=now)))
    return {"error": "", **read, "split": split, "models": models}


def slow(connection, name: str, *, now: str) -> dict:
    """One part of `SLOW`, read now; it raises what its read raised. `usage`'s `meter` is the heartbeats' (`_meter`)."""
    if name == "usage":
        return {**_month(connection, None, now), "meter": _meter(connection, now)}
    if name == "numbers":
        return _numbers(connection, now)
    raise ValueError(f"{name!r} is not a slow Metrics part")


def _past(connection, month, now, current) -> dict:
    """`month`'s read for the history panels, with this month's `meter`: the week lamps and Budget used, now stay live.
    An unread live meter is `meter_error`, not an empty list that reads as no reading. A stale kept meter keeps its
    `observed` and `stale`, so metrics.js lights no lamp from it (pack sd:7556)."""
    past = _guard(lambda: _month(connection, month, now))
    if past["error"]:
        return past
    flags = {key: current[key] for key in ("observed", "stale") if key in current} if current.get("stale") else {}
    return {**past, "meter": current.get("meter", []), **({"meter_error": current["error"]} if current["error"] else {}), **flags}


def document(connection, *, now: str, kept=None, span: str = "7d", month: str | None = None,
             window: str = "today") -> dict:
    """The Metrics page's document: every reading, each guarded on its own, and the panels no reader covers.

    `kept(name)` answers a `SLOW` part from the server's snapshot, with `observed` and `stale`; without it they are
    read now. `span` is one of `RANGES`; `6mo` adds `ranged`, read now. `month`, `YYYY-MM`, makes `usage` that
    month's read, now, the picker Operations Usage had (pack sd:7524), but its `meter` stays this month's (`_past`);
    `attention` stays on this month's too, so the rail badge does not move with the month the page shows.
    """
    if span not in RANGES:
        raise ValueError(f"{span!r} is not a Metrics range: {', '.join(RANGES)}")
    today = _stamp(now).date()
    read_slow = kept or (lambda name: slow(connection, name, now=now))
    current, trend = _guard(lambda: read_slow("usage")), _guard(lambda: _trend(connection, today))
    numbers = _guard(lambda: read_slow("numbers"))  # Kept for minutes, so `observed` reads the week they read (sd:16710).
    spend = current if month is None else _past(connection, month, now, current)
    ranged = {"ranged": _ranged(connection, now, today)} if span == "6mo" else {}
    # One read of the ship receipts serves Costs and both `phases` windows; a failed read is tried again.
    passes = functools.cache(lambda: reads.lane_passes_by_merge(connection))
    return {
        "read": now,
        "range": span,
        "attention": _attention(current, trend),
        "usage": spend,
        "trend": trend,
        "numbers": numbers,
        "scorecard": _guard(lambda: _scorecard(connection, now)), "plugins": _guard(lambda: plugin_budget.month(connection, now=now)),
        "age": _guard(lambda: _age(connection, now)),
        "observed": _guard(lambda: {"error": "", **reporting.metrics(connection, now=numbers.get("until", now))}),
        "controls": _guard(lambda: _controls(connection)),
        "ci": _guard(lambda: _ci(connection, now)),
        "lanes": _guard(lambda: _lanes(connection, now)),
        "prs": _guard(lambda: _prs(connection, now)),
        "reviews": _guard(lambda: _reviews(connection)),
        "rounds": _guard(lambda: {"error": "", **repo_fix_rounds(connection)}),
        "fixes": _guard(lambda: fix_rate(connection, now=now)),
        "asks": _guard(lambda: operator_attention(connection, now=now)),
        "costs": _guard(lambda: delivery_costs(connection, now=now, passes=passes)),
        "accuracy": _guard(lambda: {"error": "", **reads.reviewer_accuracy(
            connection, (_stamp(now) - timedelta(days=ACCURACY_DAYS)).isoformat(timespec="seconds"))}),
        "areas": _guard(lambda: area_weeks(connection, now=now)),
        "repeats": _guard(lambda: repeat_blockers(connection, now=now)), "merges": _guard(lambda: person_merged(connection, now=now)),
        "waste": _guard(lambda: waste_screen.waste(connection, now=now)),  # sd:12594, in its own module (sd:13625)
        "phases": _guard(lambda: phases(connection, now=now, window=window, passes=passes)),
        **ranged,
    }
