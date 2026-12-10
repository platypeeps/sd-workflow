---
title: Skill intake part 1, watch entries and their change digest
created: 2026-12-10
item: sd:13232
---

# Design: skill-intake-watch

## Problem

`sd skill intake` tracks repositories only to install their skills. The
operator wants to watch outside frameworks too, starting with one
named in sd:13229-13231, without installing anything. The tracked list
was never written, so no refresh record ever stuck.

## Approach

Operator ruling, note #122082 on sd:13232. Part 1 of 3.

1. A tracked entry gets a `kind`: `skill` (today's) or `watch`. It
   stays on the one setting row, `skills.intake_repos`; no new store.
   A row without `kind` reads as `skill`.
2. `--track URL --kind watch` adds a watch entry with no scope, a
   `pin` and an `item`. The item, a planning task on the checkout's
   repository, holds the entry's notes. It is found again by its
   source and URL, so a rerun makes no second item.
3. `--refresh URL` on a watch entry fetches commits and trees only
   and reports the commits, tags and changed docs since the pin. The
   first refresh sets the pin to the head and digests nothing. Only
   part 2's weekly review moves a pin once it is set.
4. Any `--track` writes a list still read from the seed, so the seed
   is written once and later records stick.

Parts 2 (the weekly review and its job) and 3 (the Intake page) are
their own items and wait on this one.

## Acceptance criteria

- `sd skill intake --track URL --kind watch` records a watch entry
  and one item for its notes.
- `--refresh` on it installs nothing and reports the commits, tags
  and changed docs since its pin.
- A `--track` on a seeded list writes it.

## Failure table

```
| step | state moved | failure | recovery | test |
| --- | --- | --- | --- | --- |
| track watch | row: entry, item None | stop before the item | rerun makes the item | test_a_watch_entry_gets_one_item_for_its_notes |
| watch_item | item row made | stop before the row write | rerun finds it by source and URL | test_a_watch_whose_item_write_was_lost_finds_its_item_again |
| write_tracked | row | row changed since read | SettingStale refuses; nothing written | test_a_write_over_a_changed_row_is_refused |
| track on a seed | row written from the seed | write refused | list stays seeded; rerun writes it | test_tracking_a_seeded_repository_writes_the_seed_once |
| refresh watch | none until the record | fetch fails | recorded as failed and raised | existing refresh failure path |
| refresh watch | row: refreshed, pin | racing first pin | first pin kept, newer record wins | test_a_watch_refresh_pins_then_digests_and_installs_nothing |
| refresh watch | none | pin force-pushed away | reported lost, not as no change | test_a_lost_pin_is_reported_not_read_as_no_change |
| refresh output | none | subject with escapes | _printable escapes it | test_a_watch_refresh_pins_then_digests_and_installs_nothing |
| --tracked view | none | a watch entry in `repos`, which the Skills page reviews, refreshes and re-tracks as a skill source | `repos` holds skill sources only; watch entries are in `watched` | test_a_watch_entry_is_listed_apart_from_the_skill_sources |
| refresh report | none | a watch report read as a skill refresh report (`skills`, `recovered`, `counts`) | the watch report holds each of those fields, empty | test_a_watch_report_holds_every_field_a_refresh_report_does |
| watch_item | item row made | the item is done: one item per source and URL refused the next track | a done item is not the open one; the next is keyed `<URL>#<done item>` | test_a_watch_whose_item_is_done_gets_a_new_item |
| row read | none | watch row of a bad shape | refused as does not read | test_a_watch_row_of_another_shape_does_not_read |
```
