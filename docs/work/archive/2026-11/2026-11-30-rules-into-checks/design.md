---
title: Move the operator's workflow rules into tool checks
created: 2026-11-30
item: sd:11282
branch: build/sd-2611
---

# Design — rules-into-checks

## Problem

The operator's global agent instructions carry workflow rules a third party would have to copy for the pack to behave.
A rule a tool enforces needs no prose; a rule only prose carries is one an agent can miss.

## Approach

Every non-blank line of six sections (GitHub 12, Standing authority 23, Commits and merges 12, Merge lane 15, Review rounds 8, Parallel work 12: 82 lines) gets one verdict:

- **enforced**: a check refuses the breach today; it names the check.
- **enforce now**: this item adds the check.
- **candidate**: a check could hold it; adding one needs the operator's yes (AGENTS.md: ask before adding a check).
- **guidance**: agent judgement or a harness setting; no pack check can see it.

Rows are numbered as the section lists them; text is shortened.

## Table

### GitHub (12)

| # | Rule | Verdict | Check or reason |
| --- | --- | --- | --- |
| G1 | GitHub MCP tools for PRs, not `gh` | guidance | tool choice inside the agent |
| G2 | load deferred MCP schemas in one call | guidance | harness |
| G3 | merge state from `pull_request_read get` | guidance | `sd-ship` reads merge state itself |
| G4 | `gh` only when no MCP tool covers it | guidance | tool choice |
| G5 | the server needs a classic PAT | guidance | machine setup |
| G6 | no GitHub issues unless `github_issues` is on | enforced | `sd-issue-guard` hook; `repo.github_issues` |
| G7 | issue in an unmanaged repo: ask first | guidance | operator call |
| G8 | map each issue to an sd item by `--ref` | guidance | judgement |
| G9 | run `sd today` before the first task | enforced | SessionStart hook prints it |
| G10 | hub session triages open job alerts | guidance | session role |
| G11 | claim an alert before triage; 24 h stale | candidate | `sd reports` could refuse a second claim |
| G12 | satellite lane failure stays a followup | guidance | judgement |

### Standing authority (23)

| # | Rule | Verdict | Check or reason |
| --- | --- | --- | --- |
| S1 | work autonomously | guidance | judgement |
| S2 | decide routine choices, note them | guidance | judgement |
| S3 | ask only for the listed risks | guidance | judgement |
| S4 | ask when two readings differ | guidance | judgement |
| S5 | one question at a time, recommended first | guidance | harness tool |
| S6 | grill sessions: one veto table | guidance | judgement |
| S7 | status line every three tool batches | guidance | harness |
| S8 | unattended run files `--kind question` | guidance | judgement |
| S9 | an answer carries `--answers` | candidate | `sd task note --kind decision` could warn |
| S10 | notify only for a critical question | guidance | judgement |
| S11 | park trigger is an item or a measurement | guidance | judgement |
| S12 | name items with their repo | guidance | prose |
| S13 | run every step yourself | guidance | judgement |
| S14 | multi-line command as one script | guidance | judgement |
| S15 | codify a repeated step in a script | guidance | judgement |
| S16 | cache-writing runs outside the lane checkout | enforced | checkout guard (sd:6001) |
| S17 | delete before you add | guidance | weekly KISS audit reports it |
| S18 | ask before adding a mechanism | guidance | judgement |
| S19 | weekly KISS audit files one item | enforced | scheduled job |
| S20 | optimize for one developer | guidance | judgement |
| S21 | every operator action on the dashboard | guidance | design |
| S22 | keep operator commands few | guidance | design |
| S23 | no force-push, no push to default | enforced | branch protection: `main` requires `sd/local-gate` |

### Commits and merges (12)

| # | Rule | Verdict | Check or reason |
| --- | --- | --- | --- |
| C1 | no attribution lines | enforce now | lane enqueue `check_lines`: `refuse_attribution` |
| C2 | lines 72, title 63 | enforced | commit-msg hook; enqueue `refuse_long_lines` |
| C3 | Conventional titles | enforced | enqueue `refuse_unconventional_title` |
| C4 | a repo's commitlint types | enforced | enqueue `check_convention` (sd:6715) |
| C5 | merge permission is `repo.runner_merge` | enforced | `sd-ship merge` reads it |
| C6 | never infer merge permission from prose | enforced | as C5: prose is not read |
| C7 | merge only through `sd-ship` | enforced | `sd/local-gate` is the required check |
| C8 | one bundle branch per repo | enforced | `sd assignments beat --start` |
| C9 | second PR needs a named reason | enforced | `--reason state-move\|in-lane\|p1` |
| C10 | `beat --start` refusal | enforced | same check as C9 |
| C11 | which findings block | guidance | review judgement |
| C12 | rebuttals need no approval | guidance | judgement |

### Merge lane (15)

| # | Rule | Verdict | Check or reason |
| --- | --- | --- | --- |
| M1 | builders merge main; lead reviews; enqueue on a clean pass | enforced | lane reuses a pass at the same head only (pack sd:5988) |
| M2 | the runner lands PRs; keep `lane watch` | guidance | session duty |
| M3 | watch every build you own | guidance | session duty |
| M4 | Copilot only on a named PR, once | enforced | `sd.copilot_review`; `--copilot-review request` |
| M5 | a person's review after the bots finish | guidance | judgement |
| M6 | builders: foreground tests, 10 minutes | guidance | builder brief |
| M7 | count gates with `sd gate status --json` | guidance | tool choice |
| M8 | stop a ship chain by process group | guidance | operating step |
| M9 | stop queued ships before merging main | candidate | the builder could refuse a merge while a ship is queued |
| M10 | enqueue only after the builder is idle | candidate | enqueue could read the build's state |
| M11 | a raised budget constant cites a measurement | guidance | lane review reads it |
| M12 | mechanical work on Sonnet | guidance | dispatch choice |
| M13 | run suites against `.ci/pack` | enforced | `make test SUITE=` uses the pinned pack |
| M14 | after a hub refresh, check service builds | candidate | `dashboard.sh health` after refresh |
| M15 | a scheduled job change waits on its approval | guidance | judgement |

### Review rounds (8)

| # | Rule | Verdict | Check or reason |
| --- | --- | --- | --- |
| R1 | failure table before round 1 | enforced | build precheck `FAILURE_TABLE_RULE` (sd:9584) |
| R2 | property test for proof code | guidance | review judgement |
| R3 | trigger: the first blocking round | guidance | names when R5 starts |
| R4 | after a pass, only add commits | enforced | a review receipt binds its head; an amend orphans it |
| R5 | one class pass, not single fixes | guidance | judgement |
| R6 | each instance in the failure table | guidance | judgement |
| R7 | name the class in the round brief | guidance | judgement |
| R8 | split the PR if the table is too wide | guidance | judgement |

### Parallel work (12)

| # | Rule | Verdict | Check or reason |
| --- | --- | --- | --- |
| P1 | one writer per checkout; one lane | enforced | the lane's runner lock per repo |
| P2 | at most 4 builders; none above load 24 | enforced | `build.machine_cap`, `build.over_load` |
| P3 | set in_progress when picked | enforced | the dispatcher claims the assignment |
| P4 | worktrees outside `~/repos` | candidate | `sd-ship` could refuse a worktree there |
| P5 | org folder layout for clones | guidance | machine layout |
| P6 | every agent gets a budget and a notice | guidance | harness |
| P7 | cancel a writer before a replacement | guidance | judgement |
| P8 | ask a rollout's owner first | guidance | judgement |
| P9 | no ship retry on a lock; no `--wait` outside | candidate | `--wait` could refuse outside a lane runner |
| P10 | clean up after a merge | enforced | Health > Remove merged |
| P11 | a lead session ends after its merges | guidance | judgement |
| P12 | bulk data under the storage root | guidance | judgement |

Count: 82 rows; 23 enforced, 1 enforce now, 7 candidates, 51 guidance.

## Lines the operator can delete

Rows marked enforced or enforce now can leave the instructions: C1-C10, M1, M4, M13, R1, R4, S16, S19, S23, P1-P3, P10, G6, G9.
Keep the reason only where the check's refusal does not already say it.
The "sd lane commands take `-C <dir>`" section can lose its `sd`/`sd-docs-lint` exception: every command takes `-C` since sd:11273.

## Acceptance criteria

- [x] The table has 82 rows, one per non-blank rule line of the six sections.
- [x] The enforce-now row has a fail-first test: `tests/test_sd_ship_body.py` `AttributionTests`.
