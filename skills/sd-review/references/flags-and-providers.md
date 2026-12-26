# sd-review flags, results and provider notes

## Flags and results

| Flag | Meaning |
|---|---|
| `--challenge` | Apply an adversarial design-challenge stance. |
| `--lens NAME` | Re-aim the prompt at a non-code subject (`research-brief`); the chain is unchanged, and a docs-only change is still read. |
| `--item NAME` | Select the active planning directory. |
| `--provider NAME` | Select one registry entry, without fallback. |
| `--explain` | Explain routing and eligibility without dispatch. |
| `--dry-run` | Print invocations without execution. |
| `--draft` | Apply draft routing. |
| `--json` | Emit structured results. |
| `--reuse-check` | Explicitly reuse eligible full-check evidence; otherwise run the deterministic gate. Never reuses in sd-workflow itself, which tracks no reuse declaration (`.github/sd-check-reuse.json`). |
| `--gate-check BRANCH` | Branch scope: run the gate as the local gate does against `origin/BRANCH`, leaving a gate receipt for the merge gate; `sd-ship prepare` passes it under `repo.ci = local`. |
| `--timeout SECONDS` | Set the per-phase timeout for the gate and each provider; unset, the gate gets `sd.gate_check_seconds` (unset 7200) and each provider 1800. |

| Exit | Meaning |
|---|---|
| 0 | Successful operation; inspect its operation and coverage before claiming completed review. |
| 1 | A finding meets the severity floor. |
| 2 | Invalid invocation or policy. |
| 3 | Preflight refusal prevents required coverage. |
| 4 | Rate limits exhaust the eligible chain. |
| 5 | Deterministic gate failure or insufficient completed reviews. |

Report completed versus requested coverage, `reviewed_by`, and every failed attempt.
One clean standalone pass is weak evidence.
Reviewers sample a change, so another pass at the same head can find what this one missed.
Two clean `--scope branch` passes have preceded a real medium finding from the `sd-ship` review at that head.
Report a clean pass as one clean pass, not as proof that the head has no defect.
Keep `rate_limited` distinct from `unavailable`.
Malformed or oversized responses do not count as completed reviews.
Retain usable findings, including unknown locations and blockers beyond output limits.

Oversized input returns measured bytes, the existing limit, and the complete path inventory before checks or provider dispatch.
Its suggested split-branch groups are advisory.
They run no review partitions and provide no aggregate approval.
Do not truncate input or count the advisory plan as completed review coverage.


## Local conventions reach the prompt

The ordinary review prompt includes the `threat-model:` line of this checkout's `CLAUDE.local.md` block through `local_conventions` (R10-D7): a finding outside it is advisory at most.
No other key of the block is sent: `reviewers` names recipients, and no reader needs `mode` or `check`.
The receipt reports `local_block_prepended`, false for a block with no `threat-model:` line.
Every prompt, with or without that line, rates a finding that needs an odd setup, rare timing or a hypothetical environment, and loses no data and leaks no secret, as advisory, and asks for its `trigger` as `out_of_model`; that field, not the reader's severity, makes it advisory (pack sd:14157).
The prompt also lists this branch's rebutted findings from `sd-ship adjudicate`, newest first, capped; a reviewer raises one again only with new evidence in either form: a check run, or `path:line` and a quote of the current code.
Synthetic provider preflight excludes that block.
When findings contradict a convention, check the supplied wording before assigning blame.
Use `sd-rules --for <path>` for applicable repository rules.

A code review prompt also names up to 8 blocker classes this repository's ship receipts hold.
They come from the 14 days before the reviewed base, grouped by family and path, with the newest summary.
An unreadable database prints one stderr line, and the review runs without them.

It also names a fixed list of checks.
Each completed outcome's `checks` has one row per check: `found`, `clear` or `n/a`, with the reader's evidence.
A check the reader gave no verdict or no evidence for reads `not looked`, never `clear`; it blocks nothing.
A planning review has no such list.


## The skill-suppression key is measured, not assumed

The `codex-json` argv carries `-c skills.include_instructions=false`.
A build that does not know the key ignores it and exits 0.
So `sd-review` probes the binary with its `debug prompt-input` subcommand, offline, at about 1.4 seconds.
Read `codex_skill_suppression` in `--explain --json`, beside `codex_preflight`.
Its `state` is `suppressed`, `unsuppressed`, `unknown`, or `not_probed`.
The probe keeps the entry's start line whole and replaces its final `exec`.
Only a render in the measured shape, a list of `message` items, counts as an answer.
`unknown` means the binary could not be asked; never read it as either answer.
`not_probed` means no `codex-json` process started, and the `reason` says why.
An actual `codex-json` run carries its own measurement in that outcome's `diagnostic.skill_suppression`.
Its `version` is the first line `--version` printed, empty when the binary could not say.
An inert key warns and never refuses; decide whether to review on that binary.

