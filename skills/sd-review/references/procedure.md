# sd-review procedure

Review locally; report findings without posting them to GitHub.
Read the sd-workflow checkout's `.claude/rules/sd-operator-defaults.md` before selecting recipients.
Use STE-Concise for findings and reports.
Report only the result, decisive evidence, unresolved findings, and next action.

## Before execution

Inspect `sd-review --explain --json` with the intended scope and modifiers.
Check recipients, every automatic fallback, review depth, author exclusions, consent, and spending limits.
Stop before checks or transmission when that plan conflicts with the operator's instructions.
Name the rejecting boundary: selection, review count, pack consent, or runtime approval.
Pack consent does not grant runtime execution approval.

Explanation keeps `status: explained` and adds a `readiness` object.
Its `status` is `ready` or `blocked`; blockers name `code`, `boundary`, `provider`, and `next_action`.
Explanation makes no check, review, or quota call and performs no durable write.
On a ready `codex-json` lane it starts one local process, the skill-suppression probe below.
`runtime_approval: not_observable` means the agent must still satisfy its execution permissions.
A ready result does not prove remote service health or OS isolation.

Read `sd config get sd.external_reviews`.
`configured` permits scoped review context to eligible configured recipients.
Machine `deny` overrides local consent.
A present repository `reviewers` list restricts recipients; an empty list denies all.
An absent key inherits standing policy; malformed local consent stops execution.
Without a grant, stop before transmission.

`remote_reviews.copilot` in `--explain --json` names the effective Copilot policy (`deep`, `never`, `always`) and its source.
The source is `machine config` when `sd.copilot_review` opts out, then `repository` when the review declaration names `copilot_review.automatic_deep`, `machine config` when `sd.copilot_review` is set, else `machine default` (`deep`).
Installation does not grant consent.

## Scopes

| `--scope` | Subject |
|---|---|
| `worktree` (default) | Uncommitted changes against `HEAD`, including untracked files. |
| `branch` | `merge-base(HEAD, base)..HEAD`; base defaults to `origin/HEAD`, then `main` or `master`. |
| `pr` | Same local resolution as `branch`; no PR-state lookup. Supply `--draft` when applicable. |
| `planning` | The active item's `prd.md`, `design.md`, and `implement.md`. Use `--item NAME` to disambiguate. |

Planning reviews use the *prd and design* point.
Branch review before publication uses *code, before merge*.
Their caps are on those rows in the sd-workflow checkout's `.claude/rules/sd-planning-adversarial-review.md`.
Do not substitute another diff or copy a cap into this procedure.

## Ordinary review

1. Use the routing decision from `sd_route.route`.
   Repository policy determines risk and depth; the registry determines eligible reviewers.
2. Review the exact resolved subject.
   Only consented, enabled, supported, independent reviewers qualify.
   The first `depth` eligible readers run at once; a failed one's slot takes the next entry in ranked registry order.
   Rate limits, missing executables, authentication failures, failed runs, and timeouts can advance that chain.
   An exhausted chain with insufficient completed coverage fails.
3. Disposition findings locally against the repository's severity floor; unset, it is `high`.
   A finding at the floor blocks, cited or not; only a repeat of a finding rebutted on this branch needs `evidence` (a check run, or `path:line` and a quote of the current code), and one without posts as advisory, marked `[downgraded: repeats a rebutted finding, no evidence cited]`.
   A finding whose `trigger` is `synthetic`, input no caller or recorded data produces, posts as advisory, marked `[advisory: no caller or recorded data carries the failing input]`, outside planning reviews and the lane's own blockers.
   Input from outside the operator's control (a network reply, another person's file or text, user-typed text) and a data-loss or secret-leak path still block on a synthetic repro.
   A finding whose `trigger` is `out_of_model` (an interrupt, a kill between two steps, rare timing, an odd setup, and no data loss and no secret leak) posts as advisory, marked `[advisory: outside the threat model: rare timing or an odd setup, no data loss, no secret leak]`, outside planning reviews and the lane's own blockers; the same corner that loses data or leaks a secret is `loss_or_leak` and blocks.
   A `synthetic` or `out_of_model` finding, or one on a design record's prose, whose own family or summary says a loss or a leak blocks too, whatever its trigger: more findings reach the lead when a reviewer words a guess as a loss.
   The report's `downgraded` counts the findings at the floor posted as advisory, `total` and `out_of_model`.
   A finding whose path and every instance is a work item's `docs/work/<item>/design.md` posts as advisory, marked `[advisory: a work item's design.md only; file it for the repo]`, outside planning reviews; skills, rules and code still block, as do its frontmatter, a copy that differs from HEAD and a data-loss or secret-leak finding.
   A finding takes the newest recorded disposition at its exact path, whole summary (case and spacing folded) and exact line; it posts as advisory only when that one is a listed rebuttal whose file is unchanged since its receipt's head (a failed diff counts as a change), so a finding that moved or whose file changed blocks again, and the lane's own blockers are never rebutted. A rebuttal that files the finding as an item (`filed as follow-up sd:N`, or a reason that starts `filed as sd:N`) holds only while that item is open past this merge: once it is done or missing, or a `Closes:` trailer of the branch or its `sd-ship` receipt closes it, the prompt lists it nowhere and a repeat blocks. The prompt lists the rebuttals recorded from 14 days before the base's commit on, at a receipt head that is the base or in base..head, at most 10, each with its line; a reused branch name inherits none, and a retry at the same head reads the receipt recorded after it.
   A second list holds the branch's findings already filed as an item that is still open, or parked, that the rebuttals do not show, at most 10, each with its reason; it asks the reader not to raise one again and holds nothing back at the gate.
   A finding whose every cited file is missing, or cited line past the file's end, on both sides of the reviewed change posts as advisory, marked `[advisory: invalid citation: no such file or line at the reviewed head]`; a citation git cannot check, and a finding that can lose data or leak a secret or names no `trigger`, still block.
   A full `--scope branch` prompt lists the acceptance criteria of each item a `Closes:` or `Refs:` trailer of the reviewed commits names, numbered: from the list, or with no list the table rows, under `## Acceptance criteria` of the item's one `docs/work/*/design.md` at the reviewed head, else the item text after `Done when:`, `Check:` or `Acceptance criteria:`, to the end of that paragraph or list or to the next `Label:`, as the lane reads a `Check:`. One that a `Waive:` line of a decision note names is left out, and the list is cut at 4,000 characters.
   A criterion the code plainly does not do comes back as a finding of family `criterion` whose summary starts `sd:N criterion K:`. At the floor it blocks when a `Closes:` trailer finishes item N; on a `Refs:` change it posts as advisory, marked `[advisory: the branch builds a slice of the item, which stays open]`, unless its trigger, family or summary says that it loses data or leaks a secret: that one blocks on a slice too. One that names no criterion sent, or whose family is not `criterion`, takes the ordinary rules.
   The report's `criteria` line says how many were sent for each item and from where, `no criteria stated`, or why none were read; a pass with none sent says nothing about the ask.
   Preserve each provider's findings and attempt outcome.
   A completed adverse review counts; it does not trigger replacement.
   A clean fallback cannot erase earlier findings.
4. Run the repository's deterministic gate through `sd-check`, after a review that does not block.
   A blocking or incomplete review runs no gate and records `check.status: not_run`; no test passed.
   Branch and `pr` scope run it in a clean detached worktree at the reviewed head, so an edit in the checkout during the run is not what passes.
   A plain `--scope branch` review, the lead's, runs none and records `check.status: not_run`: the lane's prepare gate is the one full run.
   Only that plain review, the one whose pass the lane can reuse, skips it, also when it runs as a fix verification (below). `--challenge`, which `sd-ship` always passes, `--gate-check` and `--precheck-only` keep it.
   So does every option that keeps a pass unrecorded, such as `--provider`, `--base`, `--verify-report`, `--resume-report`, `--item`, `--draft`, `--lens` and `--reuse-check`; a `--reuse-check` miss runs the check.
   Explicit `--reuse-check` can reuse eligible full-check evidence; a reused receipt runs no gate.
   A failing gate fails the review.

Deep asks two local reviews at once, the first two eligible entries on the reviewer order; cheap and standard ask the first one.
Depth is best effort: the readers that answer are the review; it passes when each one passes.
The `claude-json` reader's prompt adds the ranked instruction: trace callers and config readers, findings in production-impact order.
Skip requires none; planning, lens and challenge reviews ask at least one reader at any tier.
Enabled reviewers outside the order `sd providers list` shows require explicit `--provider NAME` selection and the same eligibility checks.
Copilot never fills the local slot.
Shipping may request it afterward through the configured `deep` tier or explicit task direction.

The registry uses read-only database controls when available.
A missing database permits file defaults without creating a database.
An unreadable database stops execution instead of ignoring operator controls.

### The builder chain

A builder runs one chain per round, in its own worktree, at HEAD.
Make no edit while it runs; a new commit starts the next round.
`LOG` is the lane log folder, `<lane root>/<repository>/lane/`.
The lane root is `SD_LANE_ROOT`, else `sd.lane_root`, else `$XDG_STATE_HOME/sd/lanes`.
`<item>` is the sd item number; `N` is the round, from 1.

```
sd-review --scope branch > "$LOG/review-<item>-rN.log" 2>&1; echo "review exit $?" >> "$LOG/review-<item>-rN.log"
```

1. Read the verdict from the `sd-review: <status>` line, which comes just before `review exit N`.
   Report it as one line: `review-<item>-rN clean`.
2. Run the line in the foreground, or as a background command that wakes the agent on exit.
   Never wait with `Monitor` or `sleep`: `Monitor` stops at 30 minutes and leaves the agent idle.
3. Use this name and no other, so each round stays findable in the lane log folder.
   To wait on lane items or their running builds, run `sd-ship lane watch --item <id>`: a bare watch never exits.
4. Run no `sd gate check` before the review: the lane's prepare gate is the one gate run.
   A pre-enqueue pass is reused only while main has not moved, so it doubles gate load.

## Flags and results

Read `skills/sd-review/references/flags-and-providers.md` in the sd-workflow checkout for the flags, the result fields, how local conventions reach the prompt, and the skill-suppression key.

## The `codex-json` entry is subscription-only (R10-D4)

`codex_preflight` requires `auth_mode == chatgpt` and no stored `OPENAI_API_KEY` field (R10-D4).
The child environment removes `CODEX_API_KEY` and `CODEX_ACCESS_TOKEN`.
Never export credentials or invoke the provider directly to bypass this refusal.
Fallback requires separately authorized, eligible entries.

Children receive only `PATH`, `HOME`, `LANG`, `TERM`, `TMPDIR`, actual OS `USER`, and registry-declared variables.
A `codex-json` entry receives the exact `CODEX_HOME` that passed authentication checks.
Environment filtering is not filesystem isolation.
Providers still run as the operator and can read accessible files.

The `claude-json` reader permits only Read, Grep, and Glob tools, with safe mode, no custom MCP servers and no saved session.
Its temporary review file contains the exact diff and required untracked or planning contents.
URL providers receive equivalent material in the request.
Neither these arguments nor protocol fixtures prove OS read confinement.

## Policy

Read the repo row's review declaration (`sd db repo declare PATH review`), or use the built-in policy when it has none.
A database that does not answer refuses; it never falls back to the default.
Policy names paths, risk, and severity; it names no provider chain.
The `never_skip` deny-list overrides docs-skip rules.

## setup-github

This is a separate, explicitly requested installation operation, not part of local review.
Mode `guest` cannot install the routing workflow (R10-D5); `full` and `minimal` can.
Before installation or drift checks, read `skills/sd-review/references/setup-github.md` in the sd-workflow checkout.
The workflow reports routing only; it requests no reviewer and posts no comment.

## Conditional procedures

Read only the applicable reference in the sd-workflow checkout:

- Before `--reuse-check`, read `skills/sd-check/references/check-receipts.md`.
  Reuse requires a tracked complete local-only declaration and a clean committed checkout.
  Legacy receipts always rerun; an unchanged HEAD alone is insufficient evidence.
- For URL-provider diagnostics, read `skills/sd-review/references/provider-recovery.md`.
  Synthetic preflight is a provider call, not a code review or an authorization shortcut.
- When judging regression evidence, read `skills/sd-review/references/test-evidence.md`.
  A passing test must fail when its target defect is introduced.

Ship fix verification uses `--scope branch --base <full ancestor SHA> --verify-report <prior JSON>`.
It reviews the committed fix range and current source for prior blockers.
Each prior blocker gets an id (`B1`, ...); it clears only when every completed reader returns `fixed` for that id with evidence.
The report must name that exact base.
Changed default-branch code remains within the reviewed tree diff.
This evidence does not authorize replacing a ship receipt with a claimed reviewed head.

A plain `--scope branch` review after fix commits runs that fix verification itself.
It verifies from the branch's last recorded lead pass when each file changed since is a file its blockers name, a test, or prose: a design record, a docs page, a README, or what `docs_skip` lists.
At least one reader reads the delta, prose alone included.
It runs no gate, and it records a pass of the new head that lane prepare reuses.
Any other file, any merge of main since, a moved review binding, or no lead pass gets the full review.
So does a lead pass that rests on a ruling, a rebuttal or a held repeat, and one the lane's early review or its own review came after.
Its stderr names the files it verifies, or why the review stays full.

## Never

- Never post findings, comments, labels, reviews, or check updates.
- Never review a different subject than the scope selected.
- Never invoke providers directly to bypass routing, authentication, consent, or severity checks.
- Never count an incomplete attempt as completed coverage.
- Never discard adverse findings during fallback.
- Never accept a repository path; cwd determines the checkout, and `-C <dir>` only changes cwd first (R10-D6).
