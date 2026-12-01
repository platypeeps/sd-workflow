feat(metrics): Phases view times train-landed pull requests

v1 of the Phases view showed `-` for prepare and post-merge on a
pull request a train landed (operator 2026-11-30, sd:11155). Each
train path now reads from the entry's own rows:

- Lead, train landed: prepare ends at its `step: train` row (the
  merged `prepare_spans` stop); post-merge runs from there.
- Lead put back after the train landed: the next claim, which
  only read the landing back (no `step: merge` or `step: train`
  of its own), prepared nothing; its span is dropped.
- Member: each prepare a train ran while it was pending
  (`sd_lane.train_spans`, split out of `_train_prepared`) is its
  prepare; the claim `train_reconciled` ended prepared nothing.
  Post-merge runs from its last train prepare.
- Member that dropped out (`train_placed`): that train prepare
  and its own claim's prepare both count; the gap is wait.
- Train refused to a lone merge: unchanged, prepare to the merge.

`reads.lane_entry_steps` now returns `preparing`, `placed` and the
entry's `train` status for these reads. The metrics page doc says
the new rule.

Closes: sd:11164
