---
title: Parallel agents without collisions
---

# Parallel agents without collisions

Two agents in one folder overwrite each other's files, and neither notices.
This page gives each writer its own folder and lands the results one at a time.
It works with plain Git; the last section names the `sd` commands.

## Decide what can run in parallel

Readers can always run side by side: a search, a review or an audit changes nothing.
Give a second writer work only when all of these hold:

- It touches other files than the first writer.
- It does not need the first writer's result.
- You can check its result on its own, with a test or a command.

Work that shares a file goes to one agent, as one branch.

**Start with two writers.** Each finished branch still needs a review, a test run and a merge, and you have one queue for those.
More writers than that queue can take leave you with old branches that conflict with main.

## Give each writer its own worktree

A worktree is a second folder on the same repository, with its own branch.

```bash
cd ~/code/example-repo
git fetch origin
git worktree add ~/worktrees/example-repo-parser -b fix/parser origin/main
```

Start the agent in that folder. A few things to know:

- **Ignored files do not come along.** A new worktree has no `.env`, no installed packages and no build output. Run the project's setup there, and copy a secret only if the task needs it.
- **Some things are still shared.** Two test runs can fight over one port, one local database or one container name. Give each worktree its own, or run those tests one at a time.
- **Keep worktrees outside your repositories folder.** A tool that scans that folder takes a worktree for another repository.

**Check:** ask each agent for `pwd` and its branch. Every answer is different, and each one is in `git worktree list`.

## Write the assignment down

An agent that starts fresh knows only what you tell it. Give it:

1. The goal, and the check that proves it.
2. The folder and the branch, and which files belong to somebody else.
3. A time limit.
4. What to hand back: commits, the test output, and what it did not finish.

Tell it to report when it stops, also when it failed. When the time is up and no report came, treat the work as failed and look.

**Stop a silent writer before you replace it.** If the first one is only slow, you have two writers in one folder again.

## Land one branch at a time

Two branches can each pass their tests and still break main together. So test each one with the current main in it, just before it merges:

```bash
cd ~/worktrees/example-repo-parser &&
git fetch origin &&
git merge origin/main &&
make check &&          # your full test command
git push -u origin fix/parser
```

The `&&` matters: without it, the push runs after a failed test too.
Open the pull request and merge it, then repeat the steps for the next branch. If main moved in between, test again.
Merge main into the branch rather than rebase it once somebody has reviewed it: the reviewed commits keep their ids.

Small related changes belong in one pull request, with one commit each. Every pull request costs a review and a full test run.

## Clean up

`git worktree remove` deletes ignored files without a word. Look first:

```bash
git -C ~/worktrees/example-repo-parser status --short --ignored --untracked-files=normal
```

Copy what you want to keep. Then confirm that main has the change, and remove the worktree and the branch:

```bash
git -C ~/code/example-repo worktree remove ~/worktrees/example-repo-parser
git -C ~/code/example-repo branch -d fix/parser
```

Do not take `branch -d` as that proof. For a pushed branch it compares with the pushed copy, not with main, so it can delete a branch that never landed.

## The same steps in `sd`

- `sd builds build 12` queues a build for task 12. An unattended builder gets its own worktree and branch.
- `sd builds beat 12 --start --worktree PATH --branch NAME --budget 45` registers an agent you started yourself, so Today lists it. `--end` closes it. A second open branch in the same repository needs `--into` or a `--reason`.
- `sd-ship lane enqueue --item 12 --title "fix: keep the last line" --body-file pr.md --deliver` puts a finished branch in the lane. `--deliver` closes the task when the branch merges; use `--associate-only` when more branches follow. One lane per repository runs the review and the full check, then merges; it can take a few ready entries together.
- `sd.machine_cap` and `sd.repo_cap` limit how many builders run; see [Settings](configuration.md).

## What remains

A worktree separates files and nothing else. The agents share your account, your logins and your machine.
For an agent you do not trust with those, use the steps in [Unattended Mac](unattended-mac.md#security).

## Reference

- In `sd`: [parallel work](current-architecture.md#parallel-work), [the lane and gates](current-architecture.md#the-lane-and-gates)
- Claude Code: [worktrees](https://code.claude.com/docs/en/worktrees), [subagents](https://code.claude.com/docs/en/sub-agents)
- Git: [git-worktree](https://git-scm.com/docs/git-worktree)
