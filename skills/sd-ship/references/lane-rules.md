# Lane rules

The rules for picking, building, reviewing, enqueueing and merging lane work.
`SKILL.md` links this file; read it before any of those steps.

## Merge and branches

- Merge permission is `repo.runner_merge` in `sd db repo list`, never prose; set it with `sd db repo runner-merge <path> manual|auto`.
- Merge only through `sd-ship prepare` then `sd-ship merge`; the review lane and required CI are part of those gates; say which PR merged and at which commit.
- A second PR needs one of three reasons: a change that moves state in steps, the bundle is already in the lane, or an urgent item (`sd task edit N --urgent`); priority grants no branch.
- One open bundle branch per repo takes every ready item, filed item and builder, one commit per item: each PR costs a review, a rebase and a serial gate.
- Set an item in_progress when you pick it for a bundle or builder, not when the build starts: Suggested hides only claimed items.
- A non-urgent item touching a file a lane branch changes waits for the next bundle.
- `sd builds beat --start` refuses a second open branch for a repo unless `--reason state-move|in-lane|urgent` names one; `urgent` takes an urgent item first, then only items of its area.
- Actions CI is off (billing); never re-enable it. `repo.ci` in `sd db repo list` names the repos using it.
- Land Dependabot PRs through `sd-ship` (who, why, revert: the system repository's local CI rollout doc).

## Review findings

- A review finding blocks only when it names a concrete failing input, command or interruption (a crash between two writes) reachable by a real caller or recorded data, or crossing a trust boundary, or on a data-loss or secret-leak path, that the change causes, in code it touched or an unchanged caller or consumer it breaks (a reader, job or file parser); file any other as an sd item, not a review round; note one outside the threat model that loses no data and leaks no secret in one line and file nothing.
- At round 3, builder and lane rounds counted together: fix each blocker on a data-loss, secret-leak or normal path once, proven by its failing test, and every new data-loss or secret-leak blocker; file every other finding as an advisory item; then ship. Drop nothing.
- A branch that changes only tests and prose gets one review round: fix each blocker once, file every other finding as an advisory item, then prepare again. `sd-ship` runs the gate alone on that later head, calls no reviewer, and names each blocker no ruling answered as a warning. A blocker the lead must rule (a loss or a leak, a trust boundary, a trigger missing or unknown) is no warning: with one unanswered, the later head is reviewed. A test counts by its file name (`test_*.py`, `*_test.*`, `*.test.*`); a make file, a script, CI configuration, a dot folder or a test module with the selector's `# select-tests: always-run` line is neither, so such a branch is reviewed each round.
- Note each follow-up on the PR and track it as an sd item; in a team repo that tracks work in Jira, also file a Jira issue where it needs team work, and name only its key on the PR.
- Reject a finding with a checkable reason, in the Status or PR thread; rebuttals need no approval.

## Review rounds

- A change that moves state in steps, or changes a guard, a parser, a journal or event matching, gets a failure table (step, state moved, failure, recovery, test) in its `design.md` or PR body before review round 1.
- New validation code carries a property test over extreme values (overflow, inf, subnormal, zero, nested input) before round 1.
- After a review pass, only add commits; never amend, rebase or squash: a moved head forces a full re-review.
- A fix covers the reported instance; a class finding becomes one follow-up item.
- Split a PR the table shows does too much; cite a deferred advisory in later rounds.

## Merge lane

- Shift failures left: each builder merges `origin/main` and reports, with no review of its own; the lead runs `sd-review -C <wt> --scope branch` in the background, sends blockers to the idle builder to fix fail-first, re-reviews, runs the touched suites and enqueues only on a clean pass, which the lane reuses at the same head; a fix commit needs a fresh lead pass, which plain `--scope branch` runs as a fix verification when the fix touches only the findings' files or tests; the lane's prepare is the one full gate: run no pre-enqueue gate.
- `sd-ship lane enqueue` the item, then keep one background `sd-ship lane watch --item A --item B …` naming your pending lane items; build no hand-run chains. The watch prints one line per item as it ends and exits 0 once every one merged, 1 at the first end that is not a delivered merge, and 3 with `ok: false` when the hub refuses it (`hub_unavailable`: a hub build mismatch). Restart it after each enqueue, an sd outage or an `ok: false` exit, naming the items still pending. After exit 1, handle the failed item first: it ends a watch that names it at the first read, so restart naming the items still pending only, and name the failed item again once it is queued again. `--mine` in place of `--item` follows every item this session built or enqueued, so an enqueue needs no restart; it reports what ended before it started, so after a failure it exits 1 again at once until the failed item is queued again, cancelled or done: watch with `--item` until then.
- Keep one background watch on every build you own, `sd builds watch --item N`; on its end, review and enqueue it or rule its blockers. Never use `sd-ship lane watch` for a teammate build (`sd builds beat --start`): it does not wait on one, and exits 0 at once where an earlier pull request of the item merged. `sd builds watch` waits until you run `sd builds beat N --end`, so act on the teammate's completion notice.
- A lead enqueues its build with no word from the operator, while `sd.auto` names `enqueue` and `repo.runner_merge` is `auto`. Its review passed at the head and the touched suites passed first. Two heads have no such pass, though the lane takes them, and wait for the operator. One is the fix head of a one-round branch whose first round blocked. One is a head whose review blocked and whose blockers are all ruled.
- It waits for the operator in three cases. The setting is `manual`, has no row or does not read. A member that names a `docs/work` design has no failure table. A blocker or a question is open on a member.
- Request Copilot only on a PR the operator names, once, on the final head; a push that leaves it stale makes merge refuse `copilot_review_stale` for the operator, whose OK sends one `--copilot-review request` on the new head (three per PR at most); a person's review only after each requested review's findings are answered.
- Never auto-retry a ship on a locked repo or use `sd-ship --wait` outside the lane.
- Count gates with `sd gate status --json`; stop a ship chain by its process group (`kill -- -<pgid>`).
- Before a builder merges main, stop every queued ship for that item; enqueue only after its final report, once `ListAgents`, where the harness has it, shows it idle; a builder never pushes to a branch handed to the lane: shared-worktree writes lost commits.
- Run mechanical builder work on Sonnet; design, review fixes and concurrency work on Opus.
- Run a suite as the gate does, `make test SUITE=<name>` against the pinned pack in `.ci/pack`.
- Pause a scheduled job, or hold its merge, while an approval it depends on is pending.

## Accepted risks of unattended runs

What `sd-ship` and its lane do with no person watching, the risk each leaves, and why it is accepted.
File names in the last column are under `skills/sd-ship/references/`.

| Power | Risk | Why it is accepted | Rests on |
| --- | --- | --- | --- |
| Enqueue: push the branch and queue it | The branch is on `origin`, and in line for a merge, before a person reads the diff. | It merges nothing: the lane's prepare still reviews and gates the head. It refuses a moved head or a conflict, and `sd-ship lane cancel` takes a pending entry back. | `procedure.md`, The sequence, step 8 |
| Merge into the default branch | A defect that both the review and the gate miss lands; a gate pass reused within 30 minutes does not see a change outside the repository. | Only `repo.runner_merge` `auto`, or an entry queued with `--manual`, permits it, at the exact reviewed head with required checks passed. A squash merge is one commit to revert. | `procedure.md`, Standing permission; `interface.md`, the `sd-ship merge` entries |
| Remove a merged branch, local and on `origin` | A commit that no other branch holds is lost once Git collects it. | A local branch goes only when its content is proven landed, a remote one only at the merged head, with a lease. The recorded tip restores either until then. | `post-merge-closeout.md`, Automatic cleanup |
| Remove a merged builder worktree | A file Git ignores, or a write from a process the check did not see, is lost for good. | `sd-ship lane run` leaves it in place. `lane watch`, `lane prune` and `sd builds prune` remove it only once its builder stopped, no process works in it and it holds only committed files and build output, never forced; `lane watch` and `lane prune` also remove one with files the `generated` declaration names. | `procedure.md`, Standing permission; `post-merge-closeout.md`, Stale worktrees |
| Reject or park a blocking finding (`sd-ship adjudicate`) | A real defect lands behind a wrong reason. | The reason is one a reader can check, a test it names must pass at that head, and the raw finding stays on record. It waives no failed check and no missing review, and it binds that head only. | Review findings, above; `adjudication.md` |
| File a blocking finding as a follow-up item and merge: past an item's 3 blocking review rounds, from the lane's 6th round on an entry the operator released, or on lines a clean merge of the default branch left alone | A real defect lands, tracked only by an item that waits on nothing. The reviewer's `trigger` decides it, and `caller` also fits a loss a real caller reaches. | It files only a trigger that names no data-loss, secret-leak or trust-boundary path, and never a finding whose own family or summary says it loses data or leaks a secret: that one waits for the lead. A round is filed whole or not at all, the gate still runs, and the finding stays on record on its item. | `procedure.md`, Recorded rebuttals |
