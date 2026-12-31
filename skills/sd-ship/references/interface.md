# sd-ship executable interface

## Executable interface

The Git repository enclosing cwd determines the target; `-C <dir>` before the
subcommand changes cwd first, as `git -C` does (R10-D6 names it).
Use the matching installed `sd_db` library.
`--database PATH` selects an explicitly provisioned workflow database: every read in the command, the repository row included, comes from it. Otherwise use operator HOME.
The runner uses its provisioned interpreter.
Prepare's gate is the one gate run; it reuses a pass only at the same head and binding (R15-D1).

For itemless work, reuse its stable review ID.
For genuinely new work, allocate it with `sd-ship review --no-item --create-record --assert-new-work --json`.
Use `--no-item --review-id ID` instead of `--item ID` for prepare, merge, observe, and reconcile.
Prepare reuses complete exact-head review evidence and recorded dispositions; otherwise it follows the same review gates.
Itemless merge requires `--manual` and `--expected-head SHA`.
After the merge, run itemless `reconcile` and `review --close-record REASON` from the default branch; the deleted feature branch needs no recreation.
Itemless publication rejects commit flags and whole-item delivery flags.
It creates no task row, `Work:` line, `Item:`, or `Delivers:` trailer.
A branch commit's `Delivers:` does not reach the squash; prepare warns and suggests `--item N`.
Never allocate another review ID to reset spent passes or discard history.

- `sd-ship prepare --item ID --deliver|--associate-only --json` reviews, pushes, and opens or reconciles the PR.
  It returns `ready_to_send` and never merges.
  `--title` and `--body-file` supply the PR description.
  Without `--title` or a stored title, a one-commit branch uses its subject; a longer branch is refused.
  Without `--body-file`, an open PR's live body is the description, found by branch when no receipt names one; reprepare preserves the delivery claim.
  Only an open PR binds: a merged or closed one that used the branch name is ignored, and prepare opens a new PR.
  Prepare refuses `pull_base_differs` before it pushes when an open PR from the branch, a draft too, targets another base: retarget it or close it.
  The sd-workflow checkout's `WORKFLOW.md`, section **The path for a change**, lists the body lines sd-ship owns.
- `sd-ship body --item ID [--body-file FILE] [--pr N]` prints the body prepare would publish and its body lint.
  With `--pr N` and without `--body-file`, it lints that pull request's live body.
  It reads no sd state, calls GitHub only for `--pr`, and exits non-zero on a refusal or a lint failure.
- Optional commits require `--path FILE` for each file and `--message-file FILE`.
  Directories and a pre-populated index are invalid.
- `sd-ship merge --item ID --expected-head SHA --manual --json` performs an explicit operator merge; `--manual` is the one merge authority.
- Merge may run from any checkout of the repository, such as a lane's checkout on the default branch.
  When the checkout's own branch holds no receipt for the item, the item's one receipt names the branch.
  `--branch BRANCH` names it when the item has more than one receipt.
  From another checkout, `--expected-head` must equal the branch's tip fetched from origin; no checkout moves.
  Matching item/head and `runner_merge: auto` on the repository row are also required.
  An author build cannot use this authority.
- Merge requires fresh ownership, enforcing protection, current default branch, exact reviewed head, and passing required checks.
  `runner_merge: auto` on the repository row answers the sole-operator question, and only that one.
  Admin you do not hold, a fork, and a remote that cannot answer still refuse.
  A merge the row allowed records that on its receipt as `row_authorized_merge`.
  A ruleset bypass refuses unless every actor is a `DeployKey` and the repository declares that exact bypass list.
  Checks that are not strict refuse unless the repository declares that exact state.
  Each declaration is an `accepted_gaps` entry in the repo row's `status` declaration, read at merge time, id `bypass` or `strict`, pinning its own fact; a `strict` entry also pins `bypass`.
  Every fact it pins must equal the live state, read as the status report reads it.
  An app, a team, a role or an admin bypass still refuses, and `sd-ship` never accepts a declaration for a missing `pull_request` rule (R14-D1).
  The receipt's `protection.accepted_gaps` names the entries a merge honoured.
  GitHub's merge rules must also pass: `mergeable` true, and `mergeable_state` `clean` or `unstable`.
  `unstable` means a check the protection does not require is pending or failed; the required ones are still read.
  Under `repo.ci = local`, merge reads GitHub's answer up to five times over 30 seconds after posting `sd/local-gate`.
  A pull request GitHub reports BEHIND refuses as `base_moved`, before the local gate runs.
  A rebase head behind a base without strict checks is gated as merged into that base; see `recovery.md`, An approved rebase branch.
  Under `repo.ci = local`, prepare runs its check as the local gate does, and its pass leaves a gate receipt.
  The merge gate at the same head and binding, within 30 minutes, reuses it, and the status says `(reused)`.
  Inputs outside the repository (external makefiles, tool files, machine state) are not bound; that window is the accepted residual risk.
  The gate's bound is `sd.gate_check_seconds` (unset 7200 s, at most 9000) in both, unless `--review-timeout` names one for prepare.
  A refusal returns `manualRequired: true`; it changes no protection and requests no reviewer.
- `--watch --wait-seconds 900` starts one bounded fail-fast CI watcher.
  A rerun watches again. A watch that fails or runs out refuses once per head; after that, merge readiness judges the checks.
  Under `repo.ci = local` it starts none: the local gate runs inside the merge and is the wait.
- `sd-ship observe --item ID --json` reads receipt and remote state without changing files, refs, or database.
  For an item with receipts on several branches and none recorded, it reads the checked-out branch's; `-C DIR` picks the checkout.
  Its `receipt` field holds the last review, a gate failure, and the local gate report; before a PR exists it reads the receipt alone.
- `sd-ship reconcile --item ID --json` fetches merge evidence in an owned clone.
  Observation alone does not establish ancestry.
  It deletes an old-shape item receipt idle 30 days once every PR from its branch reads closed, unmerged, for 30 days; the phase reads `dropped`.
  Reconciliation removes no branch, worktree, or clone.

Add `--reuse-check` to prepare or standalone review only when explicitly reusing eligible deterministic-check evidence.
Before opting in, read `skills/sd-check/references/check-receipts.md` in the sd-workflow checkout.
Reuse requires complete local-only dependencies and unchanged before-and-after identity; legacy receipts rerun.
The flag never reuses in sd-workflow itself: the pack tracks no reuse declaration (`.github/sd-check-reuse.json`), so its gate runs.
This flag does not reuse incomplete reviews or bypass source, policy, or receipt validation.

Add `--provider NAME` to prepare or standalone review only for an explicitly requested reviewer.
The selection applies to this invocation, without fallback or changes to the automatic order.
Inspect `sd-review --explain --json` with the same scope, database, history inputs, review modifiers, and `--provider NAME`.
Existing independence, capability, availability, consent, and spending checks still apply.
A conflicting selection cannot replace a completed receipt or grant another pass.
Omitting the flag preserves automatic selection for new dispatches and permits reuse of existing valid evidence.
Results report `review_selection.requested_provider`, the actual `reviewed_by` list and `asked_reviews`, the depth the route asked for, from the retained report.
Read the recovery reference before retries, fix verification, or additional reviews with an explicit provider.

`--copilot-review auto` is the prepare default.
It resolves the decision at dispatch: the machine's `sd.copilot_review` as it stands then (`deep` when unset), which wins when it opts out and is otherwise overridden by the repository's `copilot_review.automatic_deep` as the latest retained report naming it recorded it, applied to the tiers every retained pass recorded, so a later push's delta pass does not hide the branch's.
The report's own `automatic` verdict is what the policy said at review time, not the decision.
A setting changed after the review takes effect on the next prepare without another local review.
Each request binds one exact head and persists before merge.
Merge waits for a submitted review, stable review material, and verified finding dispositions.
An automatic request occurs once per pull request.
Later pushes still require a local review for the exact head and exact-head CI.
The completed Copilot review must cover the merge head, or an ancestor of it.
An ancestor clears only when the diff from it to the merge head touches nothing outside `docs/`.
Each such path must also be one the repository's policy lets skip: in `docs_skip` and not in `never_skip`.
`tests/` stays inside that surface, because a green suite cannot say a test still asserts what the reviewer approved.
A cleared ancestor is recorded as a merge warning naming it.
Use `--copilot-review request` when a later push makes the automatic review stale.
The adapter permits at most three Copilot requests per pull request.
At that cap, use existing history or a separately authorized manual abandonment.
Use `--abandon-copilot-review REASON` only during merge.
It stops waiting for the request basis on the current pull request and reviewed head.
The basis contains exact-head receipts when present.
Otherwise, it contains the latest receipt for that pull request.
No local receipt means there is nothing to abandon, and the command refuses.
It preserves request history and records a separate abandonment.
Only submitted, non-pending reviews mark matching request heads complete.
The merge refuses while any review thread is unresolved, outdated or not; a fix or a rebuttal reply, then a resolve, answers it (R14-D2).

The additive `workflow` object reports `schema_version`, `phase`, `state`, `blocker`, and `next_action`.
States are `success`, `retryable_failure`, `operator_decision`, and `policy_block`.
Blockers identify `code`, `boundary`, `retryable`, and `approval_required`.
Existing result fields and exit meanings remain authoritative; the new object does not grant permission.

Receipts bind repository, branch, item or review identity, exact head, tools, policy, and review history.
The tools bound are the `verdict` class in `lib/sd_pack/sd_ship_bindings.py`: the code `sd-review` runs, compared without comments or docstrings.
Gate and check code runs again on every `prepare` and `merge`, so a change there does not void a receipt.
When only review code moved, and none of it parses or disposes findings (`FINDING_FILES`), `sd-ship` replays `sd-review --explain` for the stored pass first.
An unchanged `request_sha256` keeps the receipt, spends no pass, and appends to `review_binding_kept`.
A moved binding refuses with "review tools or repository policy changed after review:" and names each changed file and its class.
Run `prepare` again; it re-reviews the same head in full.
`--expected-head` compares evidence; it does not replace evidence.
There is no `--reviewed-head` override.
A review that a stop (`SIGTERM`) or Ctrl-C ended releases its reserved pass, and the next `prepare` reviews again.
A killed, crashed or timed-out review retains it.

