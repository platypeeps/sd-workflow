---
title: Replace the bash test runner with a Python runner, and retire the bash 3.2 lint
created: 2026-12-21
item: sd:13610
risk: mechanism
---

# Design: run-tests-python

Rulings #125218, #138728, #145442 and #147950 on sd:13610 set this shape.
This document is the design only. No code lands with it.

## Risk

Risk: mechanism. The runner is the lane gate's own test step.
A slip in one output line stops every pack landing, so the build runs alone, not in a bundle (ruling #138728).

## Problem

`.github/scripts/run-tests.sh` (871 lines) and `.github/scripts/check-installer-coverage.sh` (120 lines) run the suite.
They must parse under macOS bash 3.2, so `make lint` keeps a bash 3.2 lane (`check-bash32-syntax.sh`) for them alone.
Bash 3.2 bugs keep costing rounds: an empty array under `set -u` (sd:14832), an apostrophe in a `$( )` comment.
The runner reports the slowest shards, not the slowest tests.

## Approach

1. Write `.github/scripts/run-tests.py`, stdlib only, for the Python the venv holds (3.15).
   It keeps every output contract in the table below, byte for byte.
2. Port `check-installer-coverage.sh` to `.github/scripts/check-installer-coverage.py` the same way.
3. Switch the `Makefile` `test` and installer recipes to the Python files.
4. Move each reader of the script's text to a constant in the Python runner, imported or read by `ast`:
   `RUNNER_GUARD` (`JEV_*`, `GIT_CONFIG_*`), `SPLIT_MODULES`, the shard rules `sd_ship_review` copies.
5. Add one line after `slowest shards:`: `slowest tests:`, the ten slowest test ids with their seconds.
   No reader parses it, so it adds no contract.
6. Delete `run-tests.sh`, `check-installer-coverage.sh` and `check-bash32-syntax.sh`.
   Delete the bash 3.2 step from `make lint`, `SD_AI_COMMAND_PACK_BASH32` from `tests/test_sd_env_names.py`, and the CONTRIBUTING lines.
   `shellcheck` stays while any tracked `*.sh` remains.
7. Update `dashboard/sd_dashboard/v2/help.md` where it names the runner or the lint lane.

Rejected: keep the shell and only drop the bash 3.2 lane. Homebrew bash 5 hides 3.2 faults, and `/bin/bash` still runs the script.

## Output contracts

Each reader below matches the runner's output or its text. The port keeps each one unchanged.

| Contract | Reader |
| --- | --- |
| `run-tests: start head=… dirty=… content=… pid=… at=…` on stderr | harness tests, orphan control |
| `run-tests: end head=… content=… pid=… exit=… at=…` | `sd_lane_base.GATE_END` |
| `test runner: workers=N shards=N` | `sd_ship_review.SHARDS_PLANNED` |
| `shard NAME: start` and `shard NAME: Ns exit=N` | `sd_ship_review`, `bin/sd-check` |
| `slowest shards:` after the shard blocks | `sd_gate_fix.ASSEMBLED` |
| `test selection: suite …` and `test selection: changed files, N of M modules` | `sd_gate_fix`, fast-path tests |
| `error: ` and `real gh calls:` lines outside a shard | `sd_ship_review.RUNNER_FAULT` |
| `.partNofM` suffix on a split module | `sd_lane_queue.SHARD_PART` |
| `export JEV_*=` and `export GIT_CONFIG_*=` in the file text | `sd_ship_review.RUNNER_GUARD` |
| `SPLIT_MODULES` in the file text | `test_run_tests_split_fixtures`, `test_suite_shape` |
| `unittest-output.log` and `.coverage.*` published at the root only on a whole run | `make test`, skipped-test gate |
| exit 0 only when every shard passed and the log published | `make test`, `sd-check` |
| slot lock written with the runner's pid, released at exit | `sd_gate_slots` |
| `SD_COVERAGE_PROCESS_START`, `SD_SHARD_PID_FILE`, `SD_TEST_ID` in each shard | coverage hook, gh guard |

## Failure table

| Step | State moved | Failure | Recovery | Test |
| --- | --- | --- | --- | --- |
| Read selection | none | `TEST_CHANGED_FILES` names a path the selector cannot map, or the selector fails | Run the full suite and say so on stderr | `test_changed_files_fast_path` (ported) |
| Take gate slot | slot lock file | No slot frees in time | Exit 1 before any test; no lock kept | `test_a_queued_gate_spends_its_timeout_waiting_and_reports_it` (ported) |
| Take gate slot | slot lock file | The runner is killed while it holds the slot | The lock names a dead pid; the next wait reclaims it | `test_a_dead_holders_slot_is_reclaimed_without_a_wait` |
| Take gate slot | slot lock file | A signal arrives before the pid is written | Release the slot; start no run | `test_a_signal_before_the_pid_is_written_releases_the_slot` (ported) |
| Plan shards | work dir | A split module holds a once-only fixture | Refuse with the error line naming the module | `test_run_tests_split_fixtures`, reading the Python constant |
| Run shards | shard logs | A shard fails | Exit 1; the log still publishes; `FAILED_SHARD` names it | New: a failing shard gives the same start and end lines as the bash runner |
| Run shards | shard processes | SIGINT, SIGTERM or SIGHUP mid-run | Kill the shard process group; publish nothing; the root keeps the last run | `test_gate_harness_isolation` (ported), `test_process_groups` |
| Run shards | shard processes | The launcher (`make`, `sd-check`) dies mid-run | The watchdog sees it gone, reaps the shard group, publishes nothing | `test_gate_harness_isolation` orphan cases (ported) |
| Run shards | gh call log | A test calls the real `gh` | `real gh calls:` block; exit 1 | `test_a_bare_gh_call_fails_the_run_naming_the_test` (ported) |
| Assemble log | work dir log | A shard log cannot be read | `error: could not assemble` line; nothing published | `test_an_assembly_write_that_fails_publishes_nothing` (ported) |
| Publish | root `.coverage.*`, `unittest-output.log` | A signal or a failed move halfway | Signals are held during the publish; `error: could not publish` line; exit 1 | `test_a_signal_during_the_publish_cannot_halve_the_root` (ported) |
| Retire bash 3.2 | `Makefile` lint | A tracked `*.sh` remains with no 3.2 parse | `shellcheck` still lints it; `make check` runs it under `/bin/bash` | `test_no_shipped_shell` |
| Whole swap | `Makefile` recipes | A reader still matches the old file text | The contract tests fail before the switch | New: each contract above has a test that runs the Python runner |

## Acceptance criteria

From check note #129619 on sd:13610:

- A test compares the suite list the Python runner discovers with the one `run-tests.sh` ran, and fails first.
- Each contract in the table above has a test that runs the Python runner.
- The run log ends with the slowest tests.
- No workflow file, `Makefile` target or tracked script runs the bash 3.2 lint.

## Non-goals

- No change to `select-tests.py`, the slot pool, or the shard split rule.
- No new flag, setting or environment variable. `PYTHON_BIN`, `TEST_WORKERS`, `TEST_SUITE`, `SD_GATE_SLOTS` keep their meaning.
- No change to CI beyond the recipe the `Makefile` runs.
