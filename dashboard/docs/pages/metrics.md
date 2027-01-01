# Metrics

Metrics is at `/metrics` (sd:2119): spend against budget, the week, the
provider scorecard, the month's usage, lane times and age in status.
Below the readings sit four groups (sd:11196): Spend (spend and budget,
usage, provider scorecard, the week), Delivery flow (time per phase, lane
times, CI health, PR waits, age in status), Review quality, and Cost and
attention. Each group shows at most three headline lines; every table and
chart sits in a `<details>` under its line, closed by default. An old
`#view=` address of a former panel opens the group that holds it. Skill use moved to
the Skills page's Usage view (sd:5881); an old `/metrics#view=skills`
address opens it there while that plugin is on (sd:16356).
It is a built-in plugin (sd:16362), in the pack's `plugins/metrics/`. Turned
off in Settings, under Plugins, the page, its reads, its writes and its files
answer 404 after a restart, the sidebar has no entry, and Today's spend line
and the Usage dropdown link no Metrics. The served process then keeps and
warms no Metrics read. `sd_dashboard/metrics_screen.py` stays in the core, as
Today reads its flaky heads and `sd reports health` its lane numbers. So does
the plugin budgets' setting row: the stop it sets holds with this page off.
`GET /api/metrics` (`metrics_screen.document`) reads sd.db and the provider
registry beside it, and writes nothing.

Dollars are the month to date, as `sd usage` reads them (`usage.read`), so the
page and the CLI agree. The design asked for dollars
this week by bill and provider; a week of spend would be a second computation
of the same ledger, so the bars show the month. The trend is each
provider's spent dollars per day for a week (`reads.spend_days`): a usage
heartbeat keeps only its newest reading, so it has no days to draw.

The week (`weekly.weekly_numbers`) and the observed activity under it
(`reporting.metrics`) read the 168 hours up to the read, its last second out
(sd:16710), in the database and in Git alike; both name the hours they span.
The server keeps the week for minutes, and the activity reads the kept week's
own hours, so the two always cover the same ones.
Reverts and commits name how many repositories' histories they read and which
were not; with none read both are unknown, never 0 (sd:16712).

Each part is guarded on its own: one that fails is unknown with its reason,
and the page reports a partial read. By model sums this month's run cost
rows per model the run reported (`cost.model`, sd:12593); a row with none
reads "not recorded", never a guessed model.

Plugins this month (sd:15847, `plugin_budget.month`) sums the cost rows that
name a plugin (`cost.plugin`) beside its budget, a `<prefix> <usd>` line of
`dashboard.plugin_budgets`. It reads this UTC month whatever month Usage
shows. A plugin whose runs pass no prefix to `realm_sweep.ask` is recorded
nowhere, so it is not listed; one with a budget says "no run recorded". Plugin
rows name the `claude` entry, so they raise its bill's spend; the scorecard
leaves them out. The dollars are the run's own `total_cost_usd`: list prices
on a subscription, not money billed. A resumed session reports its running
total there, so each row holds what it grew by (sd:16668). Builder rows written
before that, with no `call_id`, hold the running total: their sum is too high.

CI health reads the merge lane's gate runs (sd:5473): the last
checkpoint of each lane entry (`reads.lane_entries`) that ended in the last 7
days. Merged or prepared passed the gate. A failed entry is a gate failure
when its reason is sd-ship's gate refusal; a review stop or a conflict ran no
gate and counts as stopped. The flaky heads moved to Today's Needs you
(pack sd:7663), and light no Metrics lamp.

Lane times took Queue's Last 7 days (pack sd:7233): each managed lane's
median wait from enqueue to claim, median gate time (the speculative gate
plus prepare) and slowest entry, enqueue to end, from the entries' history
rows (`metrics_screen.times`, the pack's `sd_lane.lane_times`, pack sd:6006).
It reads 7 days whatever the range. A lane with no entry folds into one line;
a read that failed is its own unknown row. A median wait past an hour is
caution: the lane run files the parallel-lanes question then.

Fix rounds per repository (sd:16535, `waste_reads.repo_fix_rounds`) is a
closed table in Review quality: of each managed repository's newest 10
builds that reached review, how many needed a fix round, and the mean. A
bundle is one build; a repository with under 5 is only counted. On the
recorded builds a mean of 3 or more went with 1.4 more fix rounds in the
next build than other builds of that week had. The length of the instruction
file, a `check` target, the lane's gate time and the age of its last gate run
showed no such rise, so the page does not list them.

Review quality (sd:11190) leads with one line per
metric, each table in a closed details block. Review rounds counts each
item's build and lane rounds and their cost. A run or pass with no price on
record counts as unknown there and in Cost per pull request, never as $0: a
partly priced total reads `$x + n unknown`, and a pull request with no price
at all is in no median (sd:16709). Reviewer accuracy takes each
blocking finding a reviewer first raised in the last 30 days, once per
review stream: the lead's branch reviews and the lane's ship receipts
(`reads.reviewer_accuracy`). A finding is rejected or filed when the
branch's newest `sd-ship adjudicate` record rebutted or parked it and no
later pass blocked on it again, fixed when the same reviewer's last later
review read the change and no longer raised it at all, and no other
provider that raised it still raises it in the last review it read, and
open otherwise: another reviewer's silence fixes nothing. Two blockers at
one file and summary are two copies; a later row repeats the copy at its
line, else the next one in order, and a ruling covers the copy at its own
line. A pass whose review cleared but whose gate failed still counts as a
review (sd:11369).

Configure's reviewer order field, and a provider's Details, show each
reviewer's precision (sd:16028): its blocking findings accepted (fixed or
filed) over raised in the last 30 days, by severity, its lead and lane
reviews together. An open finding is in neither number. A reviewer with no
ruled finding shows no figure. The figure changes no order.

The observed line under The week (sd:16702) counts lead and lane review
passes, completed reviews from the streams Reviewer accuracy reads; the lane's early
review of a queued entry is a lane pass. A build run that rules on a review
records it again, and that record adds no pass. An item is delivered by
Today's Delivered rule, once however many merges it has; a close by hand
delivers nothing. Details adds the reviewer builds that ended and the items
with a ship date (`shipped_at`), which a publication has.

Cost and attention (sd:11194) holds one headline line per metric, its
table in a closed `<details>`. Areas reads the last 8 local weeks: per area
(work, personal, research), the items delivered and the run and bound
dollars spent (`metrics_screen.area_weeks`). Delivered is Today's Delivered
rule (`today.delivered`), so a task sd-ship closes counts; a publication
counts by its `shipped_at`. The last row, area spend per shipped item
(sd:15847), is all of the area's dollars over those weeks by its delivered
items: spend on work that shipped nothing counts, an unknown cost keeps its
mark, and an area with no item shows —. The rule is `AREA_RULE`: own
area first, then the repo's area. An area whose plugin
declares it of type work is work (sd:16132, `places.area_types`), research is
itself, and the rest is personal. While a plugin is skipped its area is
unknown, so Areas and the bill split say which one did not load and why, and
show no figures (`places.read_area_types`); Health names it too. A realm
list or a plugin's repo list that did not read stops both the same way
(sd:16485).

Phases (sd:11155) shows where the workflow spent time on each bundle the
lane delivered in its window: today since local midnight, 7d or 30d
(`?window=`). One stacked bar per bundle runs queue wait, build, review and
fix (split by round: full-gate lane rounds, the whole prepare of the claim
that reached the gate and failed it, and review-only rounds, all
else; the store keeps no gate-only time), lane
wait, prepare and post-merge, longest first, under a median bar; a share
strip and the median end-to-end time sit above, a table below
(`metrics_screen.phases`). The edges are rows already stored: the lead
build's `queued_at` and queue notes, each build run's `created_at`,
release and first report note, the merged lane entry's enqueue and prepare history rows
(`sd_lane.prepare_spans`), and the "Landed: merged at" note, or for a
train member its train's landing reconciled, which gets no such note,
the entry's own finish. The merged
entry is the one at the landed note's merge commit, not the build run's
last enqueue note: a lead may enqueue by hand. A member a subset retry
cancelled out of its bundle is not the bundle's, nor are its lane rounds. A bundle's review
rounds are its own build runs' and the lane reviews at its repository,
branch and merge commit together, since a branch name alone repeats
(`reads.bundle_rounds`, `reads.lane_passes_by_merge`), not the lead
item's other builds'. A bundle sent back to
its builder queues and builds again: each run's queue wait and build count
there, and review and fix runs from each report to the next queue. A retry that
resumes past the build (at the review, a fix, the enqueue or the lane
check) builds nothing: its work is review and fix. A missing
or backwards edge is `-` and draws no segment. A train lead's prepare ends
at the `step: train` row of the train that landed it, and post-merge runs
from there. Each prepare a train ran for a pending member
(`sd_lane.train_spans`) is that member's prepare, and its post-merge runs
from the last one, so it holds the train's later members and its merge; a
claim that only read the landed train back prepared nothing. A bundle counts once, with the items
that entry delivered; a merge whose delivery is still pending is counted
apart until reconcile delivers it.

The month picker in the filter row took Operations Usage's (pack sd:7524):
`?month=YYYY-MM` reads that month for Spend and Usage, and the rail badge
stays on this month. Spend draws each capped bill's burn: spend to date, the
cap rule, and in the current month the straight projection from the month's
rate, with the day it passes the cap.

Configure and Cap write (sd:3387). They post
`/api/metrics/providers` and `/api/metrics/cap`, which names the bill in its
body, with the registry revision the page read; the library refuses it once the registry, a
cap or the order policy changed. Cap asks for the new number and takes `none`
to clear. A bill a `start` entry is billed to takes no cap, except the clear of
a legacy row cap, which has no Undo. Configure asks for the enabled providers
and both orders; a blank field keeps its value. A 400 or 409 wrote nothing;
any other failure, or no answer, shows in Details as unknown. Both reread the
page after every answer. The older addresses, `/api/providers/configure` and
`/api/bills/<bill>/cap`, answer 404 (sd:16362).

Gaps from the design: the CI table has no per-day bars, and the age chart is the design's bar list
at every width.

## In Help (210)

- Metrics, at `/metrics`, built in, off on a new install, and turned on or off in Settings, under Plugins: what the work costs and how fast it is. Settled counts the contributions GitHub merged or closed, per day and per repository. The other four are groups under the readings: Spend, Delivery flow, Review quality, and Cost and attention; each shows up to three headline lines, its tables closed under them. Delivery flow's Lane queue plots each merge's lane time over the last 1, 7 or 30 days, for the repositories you check. Review quality shows how many of each repository's newest 10 builds needed a fix round: read it before you queue unattended work there. It adds the share of blocking rounds that repeated an earlier blocker and of pull requests a person merged, and Save snapshot saves those shares as a local file that names no repository. Cost and attention adds a waste line: what the last 30 days spent on cancelled builds whose own branch did not land and on items cancelled after they were built, with the repeat rounds and the lane retries; a run with no recorded cost reads as unknown. With `dashboard.metrics_bill_split` on (Settings, Dashboard), Spend shows each bill's work, personal and unassigned dollars. Spend and budget ends with Plugins this month: each plugin's model runs, dollars and budget. Set the budgets in Settings, Dashboard, one `mail 10` line per plugin (`dashboard.plugin_budgets`); a plugin at or over its budget starts no further model run until the next month, in UTC. A run that names no plugin is neither counted nor stopped. The budgets stop runs with Metrics off too. Its Areas line shows each area's spend per shipped item.
