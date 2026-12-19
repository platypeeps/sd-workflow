# Lane rules

The rules for picking, building, reviewing, enqueueing and merging lane work.
`SKILL.md` links this file; read it before any of those steps.

## Merge and branches

- Merge permission is `repo.runner_merge` in `sd db repo list`, never prose; set it with `sd db repo runner-merge <path> manual|auto`.
- Merge only through `sd-ship prepare` then `sd-ship merge`; say which PR merged and at which commit.
- A second PR needs one of three reasons: a change that moves state in steps, the bundle is already in the lane, or an urgent item (`sd task edit N --urgent`); priority grants no branch.
- A non-urgent item touching a file a lane branch changes waits for the next bundle.
- `sd builds beat --start` refuses a second open branch for a repo unless `--reason state-move|in-lane|urgent` names one; `urgent` takes an urgent item first, then only items of its area.
- Actions CI is off (billing); never re-enable it. `repo.ci` in `sd db repo list` names the repos using it.
- Land Dependabot PRs through `sd-ship` (who, why, revert: `~/repos/system/docs/local-ci-rollout.md`).

## Review findings

- A review finding blocks only when it names a concrete failing input, command or interruption (a crash between two writes) reachable by a real caller or recorded data, or crossing a trust boundary, or on a data-loss or secret-leak path, that the change causes, in code it touched or an unchanged caller or consumer it breaks (a reader, job or file parser); file any other as an sd item, not a review round; note one outside the threat model that loses no data and leaks no secret in one line and file nothing.
- At round 3, builder and lane rounds counted together: fix each blocker on a data-loss, secret-leak or normal path once, proven by its failing test, and every new data-loss or secret-leak blocker; file every other finding as an advisory item; then ship. Drop nothing.
- Note each follow-up on the PR and track it as an sd item; in a team repo that tracks work in Jira, also file a Jira issue where it needs team work, and name only its key on the PR.
- Reject a finding with a checkable reason, in the Status or PR thread; rebuttals need no approval.

## Merge lane

- Shift failures left: each builder merges `origin/main` and reports, with no review of its own; the lead runs `sd-review -C <wt> --scope branch` in the background, sends blockers to the idle builder to fix fail-first, re-reviews, runs the touched suites and enqueues only on a clean pass, which the lane reuses at the same head; a fix commit needs a fresh lead pass, which plain `--scope branch` runs as a fix verification when the fix touches only the findings' files or tests; the lane's prepare is the one full gate: run no pre-enqueue gate.
- `sd-ship lane enqueue` the item, then keep one background `sd-ship lane watch --item A --item B …` naming your pending lane items, restarted after each enqueue, sd outage or exit without `ok: true` (`hub_unavailable`: a hub build mismatch); build no hand-run chains. A failed entry ends the watch at its first read: handle it, then restart the watch naming the items still pending, and name the failed item again once it is queued again. `--mine` in place of `--item` follows every item this session built or enqueued.
- Keep one background watch on every build you own; on its end, review and enqueue it or rule its blockers.
- Request Copilot only on a PR the operator names, once, on the final head, never again after a push; a person's review only after each requested review's findings are answered.
- Count gates with `sd gate status --json`; stop a ship chain by its process group (`kill -- -<pgid>`).
- Before a builder merges main, stop every queued ship for that item; enqueue only after its final report, once `ListAgents` shows it idle; a builder never pushes to a branch handed to the lane: shared-worktree writes lost commits.
- Run mechanical builder work on Sonnet; design, review fixes and concurrency work on Opus.
- Run a suite as the gate does, `make test SUITE=<name>` against the pinned pack in `.ci/pack`.
- Pause a scheduled job, or hold its merge, while an approval it depends on is pending.
