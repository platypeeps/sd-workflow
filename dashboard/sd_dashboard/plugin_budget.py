"""A plugin's monthly model budget (sd:15847): the setting row, the stop `realm_sweep.ask` asks for before a run
starts, and Metrics' "Plugins this month" table. The sum is `ledger.exposure`'s, the one sum for a limit."""

from __future__ import annotations

import re

from sd_db import ledger, writes

from .settings_screen import PREFIX

#: The setting row: one `<prefix> <usd>` line per plugin, saved on Settings' Dashboard section.
KEY = "dashboard.plugin_budgets"
LINE = re.compile(rf"({PREFIX.pattern})\s+\$?([0-9]{{1,9}}(?:\.[0-9]{{1,6}})?)")


def parse(text: str) -> tuple[dict[str, float], list[str]]:
    """`({prefix: dollars}, problems)`. $0 is a budget: it stops every run. Blank lines are skipped."""
    budgets: dict[str, float] = {}
    problems = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        found = LINE.fullmatch(line.strip())
        if found is None:
            problems.append(f"line {number} is not a plugin's prefix and its dollars, such as 'hoa 10': {line.strip()[:60]!r}")
        elif found[1] in budgets:
            problems.append(f"line {number} repeats {found[1]}")
        else:
            budgets[found[1]] = float(found[2])
    return budgets, problems


def read(connection) -> dict[str, float]:
    """The budgets set; `ValueError` for a stored row that does not parse: unknown, never absent."""
    budgets, problems = parse(writes.read_settings(connection, [KEY]).get(KEY) or "")
    if problems:
        raise ValueError(f"{KEY}: {'; '.join(problems)}")
    return budgets


def refusal(connection, plugin: str) -> str:
    """Why `plugin` may start no model run now; "" when it may. It reads what is spent, so the run it lets start
    can pass the budget (operator ruling on sd:15847)."""
    if not PREFIX.fullmatch(plugin):
        raise ValueError(f"{plugin!r} is not a plugin's prefix")
    budget = read(connection).get(plugin)
    if budget is None:
        return ""
    month = ledger.cap_month()
    spent = ledger.exposure(connection, plugin=plugin, month=month)
    if spent < budget:
        return ""
    return (f"the {plugin} plugin spent ${spent:.2f} of its ${budget:.2f} budget this month; "
            f"its model runs start again on {ledger.cap_period_end(month)[:10]} UTC")


def month(connection, *, now: str) -> dict:
    """Each plugin with a recorded run or a budget, in `now`'s UTC month: its runs, those of unknown cost, dollars,
    budget and state. A plugin whose runs are not recorded and that has no budget is not named, never shown as $0."""
    this, budgets = ledger.cap_month(now), read(connection)
    runs = {row["plugin"]: row for row in connection.execute(
        "SELECT plugin, COUNT(*) AS runs, SUM(usd IS NULL) AS unknown FROM cost "
        "WHERE plugin IS NOT NULL AND source = 'run' AND substr(timestamp, 1, 7) = ? GROUP BY plugin", (this,))}
    rows = []
    for plugin in sorted({*runs, *budgets}):
        spent, budget = ledger.exposure(connection, plugin=plugin, month=this), budgets.get(plugin)
        state = ("no budget" if budget is None else "open" if spent < budget
                 else f"budget spent until {ledger.cap_period_end(this)[:10]}")
        rows.append({"plugin": plugin, "runs": runs[plugin]["runs"] if plugin in runs else 0,
                     "unknown": runs[plugin]["unknown"] if plugin in runs else 0,
                     "spent": spent, "budget": budget, "state": state})
    return {"error": "", "month": this, "rows": rows}
