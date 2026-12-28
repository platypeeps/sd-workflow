---
title: A budget stop per plugin, and cost per shipped item per area
created: 2026-12-27
item: sd:15847
---

# Design: cost-a-budget-stop-per-plugin

## Problem

- Plugin model runs write no `cost` row. `realm_sweep.ask` starts `claude -p`, prints the reply and drops the cost.
- So nothing can stop a plugin that spends too much, and Metrics cannot show what it spent.
- A bill cap cannot do this. `ledger.set_cap` refuses a cap on a bill that a `start` entry uses, and all plugins share the `claude` entry.
- Metrics shows items and dollars per area (`metrics_screen.area_weeks`), but no dollars per item.
- The week's "cost per shipped item" (`reads.weekly_numbers`) has no area split.

## Requirements

1. The operator sets a monthly dollar budget for a plugin on the dashboard.
2. A plugin at or over its budget starts no further model run that month.
3. A refused run names the plugin, the amount spent, the budget and the reopening date.
4. Metrics shows each plugin's spend this month beside its budget.
5. Metrics shows the cost per shipped item for each area.
6. An unknown cost shows as unknown, never as $0.

## Assumptions

- A budget covers one UTC calendar month, as a bill cap does (`ledger.cap_month`).
- A plugin with no budget has no stop. This keeps today's behaviour until the operator sets a value.
- Claude dollars are the run's own `total_cost_usd`. On a subscription they are list-price equivalents, not money billed.
- Core `claude -p` runs (Chat, issue filing, skill evaluation) are not plugin spend. They stay unrecorded here.
- "Shipped" means what `area_weeks` counts now: a delivery note with a commit, or a `shipped_at` date.
- The hoa and research plugins call the shared `ask`. The mail plugin has its own copy. Both facts come from core docstrings.

## Approach

**Cost per item per area**

- Divide each area's dollars by its items over the 8 weeks `area_weeks` already returns. Add no read and no store.
- Put the figure in the existing `#area-line` and in a new total row of the `#area-body` table. The group already holds its limit of three headlines.
- Show "—" for an area with no shipped items. Show unknown rows through `costUnknown`.
- Label it "area spend per shipped item". It includes spend on work that shipped nothing, so it differs from the weekly number.

**Attribution**

- Migration 068 adds a nullable `cost.plugin`, as `062_cost_model.sql` added `cost.model`. If 068 is taken, use the next number.
- NULL means core spend or not recorded. There is no backfill.
- `writes.record_cost` gains `plugin=None`.
- `reads.scorecard` counts each `run` row with no build as a skipped call. It must exclude rows that name a plugin, or each plugin run shows as a skip.

**The stop**

- `realm_sweep.ask` gains the keyword `plugin=None`. Without it, `ask` behaves as today, so installed plugins keep working.
- With it, `ask` does these steps:
  1. Read the plugin's budget and its month's spend. Refuse at or over the budget, before the process starts.
  2. Insert `--output-format json` directly after `argv[0]`, and run.
  3. Write one `run` row with the plugin, provider, bill, tokens, model and dollars.
  4. Print the JSON's `result` text to `out`, and judge its last line as today.
- The refusal is `(EXIT_ERROR, reason, [])`, the shape callers already record as a failed run.
- `ledger.exposure` gains a `plugin=` scope. Its docstring makes it the one sum for limits, so no second sum exists.
- Reuse `build_run.reported_model` for the model. Share the claude entry lookup in `build_run.attribution`; do not copy it.

**The budget value**

- One setting row, `dashboard.plugin_budgets`, holds lines of `<prefix> <usd>`. Metrics declares it as a `Setting` with `lines=True` and a `problems` check.
- Settings' Dashboard section then lists and saves it with existing code. The operator approved the new key (sd:15847 note #160792).
- `problems` refuses a bad prefix, a repeated prefix, and an amount that is negative or not finite. `$0` is valid and stops every run.

**On Metrics**

- The "Spend and budget" details gain a "Plugins this month" table: plugin, runs, spent, budget, state.
- The state is `open`, `budget spent until <date>` or `no budget`. The table links to the setting.
- Rows come from recorded spend and set budgets, so a plugin that does not pass `plugin=` cannot look like $0.
- A budget with no recorded run says "no run recorded".

**Rejected alternatives**

- A bill per plugin with a cap: the ledger refuses caps on `start` bills, and it would split one vendor bill into false ones.
- A manifest budget key: the operator would edit plugin files, and every plugin would need a release.
- A stop in `sweep.spawn`: it also starts runs that call no model, and it never sees the cost.

## Non-goals

- No budget for core runs, and no change to bill caps or build budgets.
- No estimate or reservation before a run.
- No backfill of past plugin spend.
- No split of plugin spend by area. A row with no item and no repository stays in `unplaced`.
- No change to the weekly "cost per shipped item".

## Failure table

| Step | State moved | Failure | Recovery | Test |
| --- | --- | --- | --- | --- |
| Migrate | `cost.plugin` added | The migration stops | It rolls back; the runner applies it again | Migration test: old rows read NULL |
| Save a budget | setting row | A line does not parse | The save is refused and names the line; the old value stays | `problems` test |
| Read budget and spend | none | The database does not answer, or the stored row does not parse | Refuse the run and name the error; the next start reads again | Failed connect: no process starts |
| Start the run | process | The binary is missing | Return today's "cannot start" error; write no row | Missing binary: no row |
| Run | the plugin's own writes | Timeout | Kill the group as today; write a row with `usd` NULL | Timeout: one unknown row |
| Read the result | none | Output is not JSON, or has no cost | Print the raw output; judge its last line; write `usd` NULL | Plain text output: one unknown row |
| Write the cost row | one `run` row | The write fails | Keep the run's verdict; print the dollars and the error to `out` | Failed write: verdict kept, error printed |

## Slices

1. **Cost per item per area.** `metrics.js`, `metrics.html` and `dashboard/docs/pages/metrics.md`. It depends on nothing.
2. **Attribution and the stop.** Migration, `record_cost`, `exposure`, `scorecard`, `ask`, the setting, and the Plugins table. It updates `docs/plugins.md`, `v2/help.md` and `metrics.md`.
3. **Plugins pass their prefix.** In sd-plugins, hoa and research pass `plugin=`, and mail replaces its own `ask` where the shared one fits. It needs slice 2 on the machine first.

The stop protects nothing until slice 3 lands. Slices 1 and 2 use the `hallmark` skill for their UI.

## Acceptance criteria

Each test fails before its slice and passes after it.

| # | Check | Result |
| --- | --- | --- |
| 1 | DOM test: work has 4 items and $20 | The Areas line and table show $5.00 per item |
| 2 | DOM test: an area has $3 and no items | It shows "—" |
| 3 | DOM test: an area has one unknown-cost row | The figure carries the unknown mark |
| 4 | The existing headline test in `test_v2_metrics.py` | It still finds exactly `cost-line`, `ask-line`, `area-line` |
| 5 | `ask(plugin="hoa")` at $10.00 spent of $10 | No process starts; the reason names hoa, both amounts and the date |
| 6 | The same call at $9.99 spent | The run starts and writes one row with `plugin = 'hoa'` |
| 7 | The same call with last month's spend only | The run starts |
| 8 | `ask` with no `plugin` | Its argv and return value match today's; it writes no row |
| 9 | `scorecard` after one plugin run | The provider's `fallthrough` does not change |
| 10 | Settings test: save `hoa 10`, then `hoa ten` | The first saves; the second is refused and the first stays |
| 11 | DOM test: one plugin over budget, one with no budget | The table shows `budget spent until <date>` and `no budget` |
| 12 | `dashboard/tests/test_plugin_surface.py` | It passes with the new keyword |
| 13 | After slice 3, a search of sd-plugins for `claude -p` starts | Each goes through `ask` with a `plugin`, or the PR names why not |
| 14 | After slice 3, one real run per plugin | Metrics lists the plugin with one run and its dollars |

## Risks

- **Overshoot, accepted.** The check runs before a start, so one run can pass the budget. Parallel runs of one plugin can each pass it.
- **Unknown cost, accepted.** A killed run adds no dollars to the sum, so repeated timeouts do not reach the budget. The table shows their count.
- **Wrong prefix.** `ask` trusts the prefix its caller passes, so a wrong one charges another plugin. Criterion 14 ties each row to a real run.
- **A bypass.** A plugin that starts `claude` itself escapes the stop. Criterion 13 is the only check on that.
- **A database outage stops plugin runs that pass `plugin=`.** This is deliberate: an unread budget is unknown, not absent.
- **Higher totals.** Plugin rows raise the `claude` bill's shown spend from slice 3 on. The Metrics page docs must say so.
- **Overlap.** Pack sd:15816 moves Metrics to a built-in plugin. Whichever lands second rebases its Metrics files.

## Not verified

- No test ran; this design changes no code.
- The sd-plugins repository was not readable here. Its callers of `ask` and the mail copy need a read before slice 3.
- The `claude` JSON output shape was read from `build_run.py`, which parses the `stream-json` result. Slice 2 confirms the `json` form with one real run.
- Whether a plugin run on a satellite can write its row was not checked. Slice 2 must test it or limit the stop to the hub.
