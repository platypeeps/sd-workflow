---
title: Six data drawings for the dashboard, each from a read its page already makes or one bounded read
created: 2026-12-25
item: sd:15866
---

# Design: dashboard-visuals

The operator chose six drawings to make the dashboard more fun to use: real data, drawn well, nothing decorative.
Items: pack sd:15866 (wins wall), sd:15855 part 1b (lane track), sd:15867 (day dial), sd:15868 (swimlane); sd-plugins sd:15869 (pond, printer card).
The mock is `docs/dashboard/2026-12-25-dashboard-visuals-design.html` in the system checkout, git-ignored, with invented data.
Pack code is cited by symbol. Plugin files, under `koi/`, `print/` and `calendar/`, are cited by line at branch `feat/sd-15830`, commit 4d73677.

## Problem

The operator asks an agent what the dashboard could show.
Last month the operator typed "status" 152 times and "what next here" 222 times.
"Status of the fixes" came 69 times and "where is N" 36 (pack sd:15855).

- **What landed.** `/api/now` holds 7 days of landings (`source:dashboard/sd_dashboard/now_screen.py::track`). Activity reads 24 hours or 7 days (`source:dashboard/sd_dashboard/activity_screen.py::RANGES`). No page shows a month or a streak.
- **What runs.** `/api/now` holds each open run with its due time (`source:dashboard/sd_dashboard/now_screen.py::builders`) and each lane entry (`source:lib/sd_db/today.py::queues`). Today draws them in the Queue view and in Details only.
- **The day ahead.** Meetings sit on Calendar and builder due times on Today. No page draws a job's slots on a clock.
- **Who ran what.** Activity lists runs as rows (`source:dashboard/sd_dashboard/activity_screen.py::runs`). A row shows no span and no due time.
- **The pond.** The Koi page is three sections of tables (`koi/pages/koi.html:28-40`). It prints each test value ungraded (`koi/pages/static/koi.js:41`).
- **The printer.** Progress is a bar 0.5 rem high (`print/pages/static/print.css:8`).

Known limits: Today's first read takes over 5 s. Text under 12 px and controls under 28 px were audit findings.
The main column is 744 px wide at 1440 px and 788 px at 820 px.
Source: screenshots of the live pages, 2026-12-25.

## Approach

Each drawing reads the document its page already holds. One adds a bounded read, and names why.
Every drawing uses the foundation's tokens unchanged.
Counts use the neutral series, state hues mark state only, and cyan marks the pick and now.
Each is inline SVG beside a list or table of the same facts.

Options weighed:

1. **Read per page (chosen).** Five drawings add no read; the wall adds one route. Cost: one new route to keep.
2. **One `/api/visuals` document.** One fetch for all six. Cost: a second copy of each fact, and Today waits on the slowest.
3. **A runs-of-the-day route for the swimlane.** One bar per run, from the `runner_run` table. Cost: a second read of what Activity's run events hold.

### The six

| Drawing | Sits | Data | New read | Height in the mock |
| --- | --- | --- | --- | --- |
| Wins wall | Activity, Events view, between the tiles and the filter bar | `source:lib/sd_db/today.py::delivered` over 53 weeks | `GET /api/activity/wins` | 234 px, 257 px coarse |
| Lane track | Today, default view, between the tiles and the filter bar | `builders`, `queues` and `lane` of `/api/now` | none | 146 px, 158 px coarse |
| Day dial | Today, top of the Timeline view | `builders` of `/api/now`; job slots; the Calendar plugin's agenda | none in the core | 362 px, 406 px coarse |
| Swimlane | Activity, a second view named Day | the run events of `/api/activity` | none; a run event gains `due` | 352 px, 408 px coarse |
| Pond | Koi, above Water changes | `/api/koi/pond` (`koi/pages/lib/koi_pond.py:200`) | none | 281 px |
| Printer card | 3D-Printing, the Printer view's panel | `/api/print/printer` (`print/pages/print.py:32-34`) | none; the camera is slice 6b | 190 px |

Under 640 px each drawing stacks above its list, and the track's stages stack.

**Wins wall.** A grid of 53 weeks by 7 days, in the display zone. A square's depth is the day's count, in four steps.
The steps are the quartiles of the days that had a landing. The key prints each range.
A day before the database's first note is hatched: no record is not zero.
Squares stay neutral (open question 1). The page's area pick narrows the wall to one area.
Each landing's area comes from the placer Activity already uses (`source:dashboard/sd_dashboard/v2/pages/activity.py::_read`).
53 weeks give 13 px squares at 744 px, so the wall is one control, not 365.
A press picks the day under the pointer. The readout row holds the controls: day before, day after, and a button to show the day's items.
Arrow keys move the pick while the readout has focus. The readout names the date, the count and each area's share.
The button lists that day's items under the wall (`?day=`). Activity's own list reads 7 days at most.
Current and longest streak are two figures in the head. The current streak may end today or yesterday.
When a read shows more landings today than the read before, today's square gets one ring.
It lasts 420 ms and animates `transform` and `opacity` only.
Under reduced motion there is no ring. In both modes a status line says how many landed since the last read.
The read is the delivered query plus one seek for the first note's day. It replaces nothing: no read holds a year.

**Lane track.** Four stage columns, Build, Review, Gate and Merge, then the count landed today.
Build and Review hold open runs by their stage (`source:dashboard/sd_dashboard/now_screen.py::STAGE`).
Gate holds a lane entry that waits or prepares. Merge holds one at its merge step.
The queues read drops an entry's step when the entry has a reason. So its lane rows gain `step`, a key of the entry already read.
A run's marker is a ring: the share of time left to its `eta`. A lane entry's marker is its state glyph.
A teammate run's `eta` is its budget's end (`source:dashboard/sd_dashboard/now_screen.py::_teammate`). Past it the run reads over budget.
A headless run's `eta` is the median of past runs. Past it the run reads past its usual time.
Both draw a dashed amber ring with a triangle, first in their stage.
A headless run with under three done runs has no ETA (`source:dashboard/sd_dashboard/now_screen.py::ETA_RUNS`). It draws a dotted ring.
A stage shows two markers, then a "more" link to the Queue view. A marker is a link to its item.
The lane keeps one `since` per entry (`source:lib/sd_db/today.py::landing`). Stage times sit only in its history rows (`source:lib/sd_pack/sd_lane_queue.py::entry_times`).
So a marker shows its time since, and no stage duration.
The track is the visible form of sd:15855's Running-now table. The table folds under it: one element, not two.

**Day dial.** A 24-hour ring, midnight at the top, in the display zone (`source:dashboard/sd_dashboard/now_screen.py::display_zone`).
Three bands, each 28 px (32 px coarse): meetings, job slots and builder runs.
A slot shows its last result. A run spans its start to its `eta`.
The hand is the time of the read, and the rim is thicker up to it. The dial moves on the page's read, never on a timer.
It does not fit beside the tiles: the main column is 744 px, and Needs you starts at 400 px. So it opens the Timeline view.
The rows beside the ring are the controls. Each is a link, and the row in focus marks its arc.
Job slots come from the inventory `/api/now` already reads (`source:lib/sd_db/operations.py::inventory`).
Today's rows keep only failing jobs (`source:dashboard/sd_dashboard/now_screen.py::job_rows`). The document gains `jobs_day`: each job's slots today and its last result.
A job with no calendar slot has no mark.
Meetings come from the Calendar plugin's `GET /api/calendar/agenda` (`calendar/pages/calendar.py:104`).
The page asks it only when `window.SHELL_PLUGINS` lists the route `/calendar` and the Timeline view shows.
The core names one plugin route, as it names the mail plugin's module (`source:dashboard/sd_dashboard/now_screen.py::_mail`).
Rejected: a manifest key for day bands. It is a new mechanism for one reader.
A declined meeting is a dashed outline and a struck-through row, as the Calendar page marks it (`calendar/pages/static/calendar.js:23`).
An all-day event has no arc. It is a row in the list.
No on-call band: the on-call plugin reads no shift start or end (its `pages/lib`, read 2026-12-25).

**Swimlane.** One lane per repository, sorted by first start (open question 5).
The bars are Activity's run events (`source:dashboard/sd_dashboard/activity_screen.py::runs`).
Each event holds its repository, item, start, end and status. So the view adds no read.
A run event gains one key, `due`: its start plus the build row's budget, which the read already selects (`source:lib/sd_db/operations.py::build_state`).
The database records no lead session for a teammate run. Its `owner` is the login name (`source:lib/sd_db/teammate.py::start`), and its `session_id` is empty.
A bar is one build of one item, from its start to its end, or to now. Bars that overlap in a lane stack in rows.
A bar takes the event's own state. A teammate run always ends `done` (`source:lib/sd_db/teammate.py::end`).
So an ended bar says landed only when its item has a merge mark that day.
The due time is a line on the bar, hatched amber past it. A build with no budget has no line.
A bar 28 px wide or more is a link to its item. A narrower bar keeps its true width; the table under the chart reaches it.
The axis spans the hours the day used, 8 at least. Landed and Jobs are rows of marks from the same document.
Today draws from the 24 hours in hand. An earlier day draws from Activity's 7-day read, which Today's chart already asks.
So the day picker goes back 6 days.

**Pond.** One plain basin; a pond asset holds no outline (`home/pages/lib/home_assets.py:69`).
One mark per fish, its length from the last measured size (`koi/pages/static/koi.js:14`). A fish with no size is an outline.
A fish is a button that picks its row in the Fish table. Its place comes from its id, so it stays put.
The water shows the last test's age against the weekly care task (`koi/pages/lib/koi_pond.py:58`).
It is plain to 14 days, half hatched after, and fully hatched past 35 days or with no test.
Those are twice and five times the interval, the foundation's rule for a stale and an unknown reading.
Beside it: the last test's values, the last change, the percent replaced, and the next care task's due date.
No "next change" is recorded: changes come from Home Assistant's history (`koi/pages/lib/koi_pond.py:11-16`).

**Printer card.** A ring replaces the bar (`print/pages/static/print.js:32`), with the percent inside. The read gives percent, not layers.
Each state keeps its word and glyph (`print/pages/static/print.js:13-14`) and gains a ring shape.
Idle and ready: an empty ring. Printing and busy: a solid arc. Paused and stopped: a dashed arc. Attention: an arc with a triangle.
Error: a broken ring with a square. Finished: a closed ring with a dot. A printer that was not read: a hatched disc.
The page reads no camera picture today (`print/pages/print.py:3`). Slice 6b adds it after open question 4.

### Opt-in and off switch

The drawings are views. They write nothing, send nothing and decide nothing, so no setting turns them on.
The wall's read runs once per page read, after the page's own. A plugin drawing leaves with its plugin.
To turn one off, revert its slice. It leaves no row and no file.

### Privacy and security

Nothing leaves the machine. Meeting titles reach the browser from the Calendar plugin's own route, as on the Calendar page.
The camera picture would pass from the printer through the dashboard to the browser: never stored, never logged, `no-store`.
Tests, screenshots and the mock use invented items, `example/widgets` repositories and no person, place or host.

## Non-goals

- No sound, no mascot, no chart library, no canvas, no timer and no polling.
- No hue beside the foundation's, unless the operator rules otherwise (open question 1).
- No stage duration on the lane track, and no read of `item.shipped_at`: 31 of 15816 items hold one.
- No on-call band until that plugin reads a shift. No press that starts, pauses or cancels a print.
- No lane-entry bars in the swimlane. The lane track shows the lane.

## Failure table

| Case | Today | With this | Test |
| --- | --- | --- | --- |
| The wall's read fails | no wall | The band is hatched and says "The wall was not read" with the reason | `test_a_wall_read_that_failed_says_not_read` (new) |
| A year with no landing | no wall | "Nothing landed yet." in words, no grid | `test_a_year_with_no_landing_says_so` (new) |
| Days before the first note | no wall | Hatched squares, never depth zero | `test_days_before_the_first_note_are_hatched` (new) |
| The builders or the queues were not read | Queue view says not read | The track says which part was not read; the other part still draws | `test_the_track_says_which_part_was_not_read` (new) |
| A teammate run is past its budget | `stalled` in Details | A dashed amber ring with a triangle, first in its stage; "1 over budget" in the summary | `test_a_run_past_its_budget_draws_over_budget` (new) |
| A run has no ETA | no ETA in Details | A dotted ring and "no ETA" | `test_a_run_with_no_eta_draws_no_arc` (new) |
| Nothing runs | Queue view is empty | One line: "Nothing is running." | `test_nothing_running_is_one_line` (new) |
| The Calendar plugin is absent | no dial | No meetings band; the ring closes up; the page asks no agenda | `test_the_dial_asks_no_agenda_without_the_plugin` (new) |
| The agenda read fails, or answers `unknown` | Calendar page says so | The meetings band is hatched; the key says why; the other bands draw | `test_an_agenda_not_read_hatches_its_band` (new) |
| A day with no meeting, slot or run | no dial | Ticks and the hand, and "Nothing on the day yet." | `test_an_empty_day_says_so` (new) |
| Activity's read fails | the page says not read | The Day view is a hatched band: "The runs of the day were not read" | `test_a_day_not_read_is_unknown` (new) |
| A day with no run | no swimlane | "No run on that day." | `test_a_day_with_no_run_says_so` (new) |
| The Koi or 3D-Printing plugin is absent | no page | No page; the core draws nothing of theirs | none: the page is the plugin's |
| The Home plugin is absent | a "Not read" note (`koi/pages/static/koi.js:66`) | The same words in the pond's band; no basin | `test_no_home_plugin_draws_no_basin` (new) |
| No water test, or one older than 35 days | a table with no row | A fully hatched basin and "No water test yet" | `test_no_test_is_unknown_water` (new) |
| The printer does not answer | the word "Not reachable" | A hatched disc, the same word and the reason | `test_a_printer_that_is_down_draws_offline` (new) |
| The job read fails | no bar, a reason | The ring shows no percent; "No job" is not said | `test_a_job_not_read_is_not_no_job` (new) |
| No camera picture | none read | Words: "No camera picture", never an empty box | `test_no_picture_is_said_in_words` (new) |

## Slices

They build in this order and land with one merge. Each leaves its page working alone.

1. **Lane track** (pack sd:15855). No new read. The smallest useful one: it answers "what runs".
2. **Wins wall** (pack sd:15866). `/api/activity/wins`: per-day counts by area, and `?day=` for one day's rows.
3. **Swimlane** (pack sd:15868). `due` on Activity's run events, and the Day view beside Events in `dashboard/sd_dashboard/v2/static/activity.js`.
4. **Day dial** (pack sd:15867). `jobs_day` in `/api/now`; the dial above the chart `dayTrack` draws in `dashboard/sd_dashboard/v2/static/today.js`. It builds after slice 1.
5. **Pond** (sd-plugins sd:15869). No new read, no new key.
6. **Printer card** (sd-plugins sd:15869). 6a: the ring and the states. 6b: the camera picture, after open question 4.

Each slice adds one line to Help (`dashboard/sd_dashboard/v2/help.md`, or the plugin's own doc).

## Acceptance criteria

- [ ] `make check` exits 0 in the pack, and `make test` exits 0 in the plugin repository.
- [ ] Each test the failure table names fails before its slice and passes after.
- [ ] At 1440x900 with the track drawn, the first Needs you row starts above 800 px. It starts at 596 px today.
- [ ] At 820x1180 no page scrolls sideways, and no text in a drawing is under 12 px.
- [ ] No link or button in a drawing is under 28 px, or under 32 px with a coarse pointer.
- [ ] `/api/activity/wins` answers in under 250 ms on the live database. The delivered query took 81 ms for 7458 rows.
- [ ] The Day view sends no request but `/api/activity`.
- [ ] `/api/now` runs no query it did not run before slices 1 and 4.
- [ ] With `prefers-reduced-motion: reduce`, no drawing animates.
- [ ] Each drawing's table or list holds every fact its marks hold.

## Risks

- Accepted: the wall is one control with 13 px squares. If an audit counts each square, it becomes 26 weeks at 28 px.
- Accepted: the wall adds 234 px above Activity's list. Go back: fold it to its head line.
- Accepted: the track adds 146 px above Needs you. Go back: draw it in the Queue view only.
- Accepted: the dial waits behind a view. It costs one press to see.
- Accepted: quartile steps shift as the year changes. The key prints the ranges, so a square never lies.
- Accepted: a busy day draws 100 bars in 13 lanes. The `runner_run` table held 14 to 100 runs a day over 8 days.
- Accepted: a short run is a thin bar, and only the table reaches it.
- Accepted: Activity drops a run that neither started nor ended inside its range. The day misses that bar.
- Accepted: the core names `/api/calendar/agenda`. If the plugin renames it, the band is hatched and says why.
- Accepted: the wall's route makes two queries, not one. The second reads one row.
- Not checked: whether the printer serves a camera picture on its local interface.
- Not checked: whether a retried build's start is its first run's. Not checked: the pages under 640 px, and Light theme.

## Measurement

Status prompts per 30 days, counted as pack sd:15855 counted them: 479 across the four phrasings before.
The lead session reads it on 2027-01-25. The lane track did its job if the count is under 240.

## Open questions

1. **The wall's colour.** The operator asked for colour by area. The foundation allows state hues and cyan only, and no area token exists.
   - Neutral depth, areas by the pick and the readout (Recommended): the design above; no foundation change.
   - Area hues: new tokens in the foundation and a change to its colour rule. The rail lists more than ten areas.
2. **The pond's water colour.** Nothing grades a test value today, so colour by value needs ranges.
   - A setting row `koi.ranges`, one `<test>|<low>|<high>` line each (Recommended): water takes the worst value's state colour. A new key; it replaces nothing.
   - No ranges: the water shows the test's age only, as slice 5 builds it.
3. **Moving fish.** The foundation allows functional motion only.
   - Still fish (Recommended): the rule holds.
   - A slow drift, off under reduced motion: an exception written in the plugin's doc.
4. **The camera picture.** It shows a room, and the page reads none today.
   - Add one bounded read of the printer's camera, local only, never stored (Recommended): slice 6b.
   - Leave it out: the card says so in words.
5. **The swimlane's lanes.** The operator asked for one lane per session. No run records its lead session.
   - One lane per repository (Recommended): every run has one, and past days draw too.
   - One lane per lead session: `sd teammate start` writes the harness session, as a lane enqueue does (`source:lib/sd_pack/sd_lane_checks.py::session_field`).
     Activity's run event then carries it. Older runs have none, and a lane's label is an id.
