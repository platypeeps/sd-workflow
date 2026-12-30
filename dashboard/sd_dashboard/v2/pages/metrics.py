"""Metrics (sd:2119): spend against budget, the week, providers, the month's usage and age in status, from
the reads the retired Usage and Progress areas made. Its Cap and Configure post /api/bills/<bill>/cap and
/api/providers/configure (sd:3387). It reads the current month, `?month=YYYY-MM` any other, the picker Operations
Usage had (pack sd:7524), and with `?range=6mo` the last six months by bill (pack sd:7208). `?window=` is the phases
view's window, today (the default), 7d or 30d (sd:11155). `/api/metrics/lane-runs` is the lane queue report (sd:14215):
`?days=` 1, 7 (the default) or 30, and one `?repo=owner/name` per lane, none for every lane. `/api/metrics/snapshot` is
the shareable snapshot the page saves as a file, which names no repository (sd:12591)."""

from __future__ import annotations

import re

from . import Api, Page, Setting


def _budgets(text):
    from ... import plugin_budget

    return plugin_budget.parse(text)[1]


def _read(read):
    from ... import metrics_screen

    asked = read.parameters
    span, month = asked.get("range", ["7d"]), asked.get("month", [None])
    window = asked.get("window", ["today"])
    if (set(asked) - {"range", "month", "window"} or len(span) != 1 or span[0] not in metrics_screen.RANGES
            or len(month) != 1 or (month[0] is not None and not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", month[0]))
            or len(window) != 1 or window[0] not in metrics_screen.PHASE_WINDOWS):
        return 400, {"error": f"Metrics takes a range, {' or '.join(metrics_screen.RANGES)}, a month, YYYY-MM, and a "
                              f"phases window, {', '.join(metrics_screen.PHASE_WINDOWS)}."}
    return metrics_screen.document(read.connection, now=read.now, kept=read.metrics, span=span[0], month=month[0],
                                   window=window[0])


def _snapshot(read):
    from ... import metrics_screen

    if read.parameters:
        return 400, {"error": "The snapshot takes no parameters."}
    return metrics_screen.snapshot(read.connection, now=read.now)


def _lane_runs(read):
    from ... import lane_runs

    asked = read.parameters
    days, repos = asked.get("days", ["7"]), asked.get("repo", [])
    if set(asked) - {"days", "repo"} or len(days) != 1 or days[0] not in {str(n) for n in lane_runs.DAYS} \
            or len(repos) > 100 or not all(lane_runs.REPOSITORY.fullmatch(repo) for repo in repos):
        return 400, {"error": f"The lane report takes days, {' or '.join(map(str, lane_runs.DAYS))}, and repo, "
                              "owner/name in lowercase, once per lane."}
    return lane_runs.read(read.connection, now=read.now, days=int(days[0]), repositories=repos)


PAGE = Page(
    section="Metrics",
    routes=("/metrics",),
    html="metrics.html",
    item="sd:2119",
    api=(Api("/api/metrics", _read, query=True), Api("/api/metrics/lane-runs", _lane_runs, query=True),
         # sd:12591: the shareable snapshot, which the page saves as a local file.
         Api("/api/metrics/snapshot", _snapshot, query=True)),
    count="/api/metrics",
    # sd:12604: Spend's per-bill work and personal split, off unless the operator turns it on.
    settings=(Setting("dashboard.metrics_bill_split", "Metrics' Spend splits each bill's month into work, personal and "
                      "unassigned dollars, by the realm rule its area split uses: on or off. Unset is off. The split is read with "
                      "the month it splits, so a change shows when the page next reads that month.", "on|off"),
              Setting("dashboard.plugin_budgets", "Each plugin's model budget for a calendar month, in UTC: one <prefix> <usd> "
                      "line per plugin, such as mail 10. A plugin at or over its budget starts no further model run that "
                      "month; a run under way finishes, so one can pass it. 0 stops every run, and a plugin with no line "
                      "has no stop. A run its plugin starts without its prefix is neither counted nor stopped. "
                      "Metrics shows each plugin's spend beside its budget.", lines=True, problems=_budgets)),
)
