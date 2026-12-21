---
title: The coding workflow
eyebrow: How work gets built here
stand: A change starts as a row in a database, and reaches done only when a remote merge is confirmed. This is what happens in between, and where it stops.
---

## Start here

A **row** in the shared `sd` database is the work item and holds its status.
The dashboard, the runner and every session on this machine read that row
without a network call. One command files it, from the repository's checkout:

```sh
sd task add "<title>" --priority 3
```

It refuses a task with no `--priority`: 1 is most urgent, 3 the usual.

A **folder** under `docs/work/` is optional: an item that moves state in
steps gets one, holding a single `design.md`. The folder never makes a row.

@diagram coding-pipeline

## The row and what moves it

`sd task add` files the item as `planning`, in the repository of the
checkout it runs from; `--belongs-to <path>` files it for another. The row
carries no `branch` until a build claims the item.

A work item moves through six statuses:

| Status | What it means | What moves it there |
|---|---|---|
| `planning` | The item exists; no branch, no work | `sd task add`, always |
| `ready` | Acceptance criteria stated, no open `BLOCKING:` line | `sd task status N ready`, as a deliberate promotion |
| `in_progress` | Work started; the row carries a `branch:` | Branch created |
| `ready_to_send` | An author session finished cleanly | The runner, never a person |
| `blocked` | A hard stop, with its evidence named | The runner, or a manual block |
| `done` | Terminal | Verified delivery or explicit cancellation |

Two of those deserve emphasis.

**`ready_to_send` is written only by the runner.** It is the trigger that an
automatic-merge sweep watches, and it exists for work items only. The
narrower status set used by tasks, personal items and followups has no such
value.

**`done` cannot be hand-set.** A direct status write to `done` on a work item
is refused outright — completion needs `deliver_work` with verified remote
merge ancestry, or `cancel_work` with an explicit cancellation receipt. A
whole-item merge that carried `Item:` where `Delivers:` was meant completes
only through `deliver_associated_work`, which takes a reason, checks the same
ancestry and the `Item:` trailer, and marks the receipt as after the fact. Once
the item is done, re-delivering with a matching outcome is a no-op, and
re-delivering with a different one is refused rather than silently
reclassified. A task or followup cancels through the same `cancel_work`,
called with `task_guard` (sd:1005); its receipt drops if the task reopens.

## The gates, in the order they run

A change meets deterministic gates before any model is asked anything.

**`sd-check`** runs whatever this repository calls check, test or lint. It
reports one of four states, and `absent` is deliberately not a failure. If it
fails, `sd-review` stops there and no provider is dispatched — a failing
deterministic gate is a failing review, and there is no point asking a model
to guess at a change that does not build.

**`sd-review`** classifies the diff into a tier, resolves a reviewer chain,
dispatches, and disposes of each finding locally as blocking or advisory. It
never posts to GitHub. The full detail lives in
[Code review](code-review.html).

**`make check`** is the merge gate. `sd-ship merge` runs it through `sd-check`
and posts `sd/local-gate`, the one required check; GitHub Actions CI is off.
What it runs is each repository's own. In the system checkout it runs
`tests/check.sh`: one preflight, then the legs in parallel, plus the
macOS-only suites on a Mac; the first failed job stops the others. The
preflight runs once, before any leg:

1. `sd-docs-lint`, from the repository root with no `--work-dir`
2. the system checkout's `tests/test_jev_contract.py`
3. its `tests/test_product_name.py`, which fails naming each tracked line that
   names an employer's product outside the folders kept for it
4. a guard that enumerates `*/tests/test_*.py` from the filesystem and fails
   naming any folder no `run_suite` line names

The guard closes a specific failure: a suite that exists but was never
wired into a leg stays silently green. The guard reads the filesystem rather than
a list, so it cannot drift behind the tree.

A skipped test fails the check. That is deliberate, and `run_suite` refuses both a
`skipped=` count above zero and a missing `Ran N tests` summary line.

## One permission, and what it cannot override

Merging without a human clicking merge depends on one setting, plus a thing
it cannot override.

- **`repo.runner_merge`** is a per-repository database column, `manual` by
  default, the last field of `sd db repo list`. Only `auto` lets a session
  merge in-scope work without asking, and only through `sd-ship prepare`
  then `sd-ship merge`.
- **Branch protection** on GitHub is not that setting, and nothing local
  overrides it.

Read the setting; never infer merge permission from prose.

## What a pull request must say

One line, at the start of a line, naming the row it advances:

```
Work: sd:402
```

The value is either a `docs/work` path resolving to a directory with a
`prd.md`, or `sd:<positive integer>`. `sd-docs-lint --pr-body` checks it,
and fails a second `Work:` line and a malformed id — `sd:0402` and `sd:+402`
do not pass.

Two things this rule does **not** do, both worth knowing:

- A body with **no** `Work:` line is a note, not a failure. The rule exists
  for the claim being wrong, not for the claim being absent.
- Nothing checks that the row exists or is yours. `sd-ship` writes the line
  for the item it is shipping; a hand-typed id is verified nowhere.

So the gate checks spelling. It does not check truth.

## Where this fits

The pack's `WORKFLOW.md` holds the overview of the whole workflow and its
glossary, and the dashboard's Help (`dashboard/sd_dashboard/v2/help.md`) holds each rule once. This document
is how those steps look in practice: the `docs/work` layout, the runner, the
check legs, the row-based tracking.

## Status

**Verified when this page moved to the pack (sd:13545).** That `sd task add`
refuses a task with no `--priority`; that each pack command named here
exists; that merge permission is `repo.runner_merge`.

**Carried over, not verified again.** The status list and the refusal of a
direct write to `done`; the `Work:` line grammar; the system checkout's
preflight steps and its unwired-suite guard.

**Not verified here.** Whether any individual repository currently sets
`repo.runner_merge` to `auto` — that is a per-repository database value, not a
property of this document. Read it rather than assuming.
