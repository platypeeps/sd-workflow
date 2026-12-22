---
title: "Builds: at the review round cap, drop the bundle members the cap does not name"
created: 2026-12-20
item: sd:15113
branch: build/sd-4600
---

# Design: round-cap split

## Problem

A bundle run past the item round cap (`ITEM_ROUNDS`) ends blocked with one
question on its lead (`FixSteps.capped_end`). The whole bundle then waits on
the lead's ruling, the members the cap does not name too. They have review
rounds left, yet they ship only with the capped ones.

The bundle drop (`lib/sd_pack/sd_bundle_drop.py`) takes one member out per
ended run, and `drop_plan` refuses while a run's question waits on the lead.
So no drop could take the uncapped members out at the cap.

## Ruling

Note #147855 on sd:15113: extend the drop to a set. Once the capped run ends,
drop every uncapped member in one split. Each rebuilds alone from the base,
its old commits named in a note. The capped members stay on a new lead.

## Approach

1. `capped_end` asks its question on the lead and ends the run blocked, as
   before. In the question's transaction it records the split: a
   `build-cap-split:<run>` checkpoint naming the question and the uncapped
   members, the ones the run delivers (not `skipped`) that the cap does not
   name. Any stop after it leaves today's state: the whole bundle waits on
   the question.
2. A blocked run keeps its lease until the reap reads its supervisor gone
   (`_release`), and a drop refuses a held run. So the dispatch tick runs
   the split, after its reap: `split_capped` takes each open record of a
   released run of this host, and leaves a live run's record alone: the
   record lands before `finish` ends the run. It resolves the record
   first, then calls `drop_item(..., also=..., asked=N)` once. `N` is the
   run's question.
3. `drop_plan` takes a set: `item` plus `also`. Each one must be a member of
   the same ended bundle. The kept members are the rest, under the new lead.
   `asked` names the one question the waits checks pass over. It must be the
   open round-cap question this run asked on the lead, with no standing
   ruling; any other question still refuses.
4. `drop_writes` reads the plan again, as before, then in one transaction:
   resolves question `N`, cancels each dropped row, queues the kept rows under
   the new lead and queues each dropped item alone, with its own note.
5. A refused split writes one comment on the lead and leaves the question
   open: the bundle waits whole, as before. If an answer refused it, the
   comment says the ruling covers the whole bundle.

The new lead's first run checks the kept work without the dropped members
(the drop's finding), then reviews. Past the cap it asks the round-cap
question on the new lead, from its own run.

### Why the new lead asks again

Note #147855 says to ask the cap question on the new lead. The new lead asks
it from its own first run; the old question is not moved.

The ruling round binds each ruling to the round it rules. That binding uses
the round's head (`ROUND_HEAD`), its blocker places, its round file and
`RULINGS_APPLIED`, each keyed by the build id. The split cherry-picks every
kept commit, so the heads and lines differ. The old blockers would land on
the wrong lines. The cost is one builder run and one review on the new lead.

## Failure table

```text
| Step | State moved | Failure | Recovery | Test |
|---|---|---|---|---|
| ask | question on lead | supervisor stops | `once` asks no twice; question stands, bundle whole | existing cap tests |
| ask | record, run live | tick before `finish` ends the run | record waits for a later tick | test_a_tick_before_the_run_ends_leaves_its_split_for_later |
| end | run blocked, lease held | tick before the release | record waits for a later tick | test_a_held_run_splits_only_once_the_reap_releases_it |
| tick | record resolved | stop before the drop | no split; question stands, bundle whole | test_a_held_run_splits_only_once_the_reap_releases_it |
| tick | nothing | a member waits on its own question | asked since the claim: set aside, parked; older: kept | test_a_member_with_an_open_question_is_not_split_off |
| plan | nothing | a commit cites no item, a member moved, a design | DropRefused: comment on lead, question stands | test_a_refused_round_cap_split_leaves_the_question_for_the_bundle |
| plan | nothing | another question waits | refused: only `asked` is passed over | test_the_split_passes_over_only_its_own_question |
| reserve | reserved build row | stop after | existing: drop_release on refusal | existing drop tests |
| split | new branch, worktree | cherry-pick fails | undo_split removes both, row released | existing drop tests |
| writes | rows, question | plan changed or question answered meanwhile | refused in the transaction; split undone; question stands | test_an_answer_before_the_writes_refuses_the_split |
| plan | nothing | question answered before the tick | refused; comment says the ruling covers the bundle | test_a_split_refused_by_an_answer_says_the_answer_rules_the_bundle |
| writes | rows, question | commit lands | dropped items queued alone, kept on new lead, question resolved | test_a_capped_run_drops_its_uncapped_members |
| replay | none | a second tick | the record is resolved; no second split | test_a_held_run_splits_only_once_the_reap_releases_it |
```

## Acceptance criteria

1. A run past the cap with an uncapped member drops it in one split: it
   queues alone, the capped members queue on a new lead, and the run's
   question is resolved.
2. An uncapped lead builds alone, and a capped member leads the kept bundle.
3. A bundle whose members are all capped drops nothing.
4. Any other open question, or an answer before the writes, refuses the split.
   The question then stays open for the whole bundle, and a comment says why.

## Out of scope

- The operator's `sd builds build ID --drop` keeps its one-item form.
- A bundle whose members are all capped asks as before, with no split.
