# Workflow

How the pack expects to be used. One person does most of the work. Other
people see pull requests and merged commits, and nothing else the pack makes.
Every default below serves that person. Anything that would show a personal
process to someone else is off unless this file says otherwise.

## Glossary

One word per thing in the build flow, in CLI output, dashboard labels and docs (pack sd:11274).

| Word | What it is |
| --- | --- |
| item | One row of work: `sd task show N`, named `sd:N`. |
| build | One numbered builder job the runner claims (`sd builds`); also the verb, the Build control on Tasks. |
| bundle | The items one build carries, on one branch, landing as one pull request. |
| run | One attempt at a build; its id shows in logs only. |
| lane | The serial merge queue each repository lands through (`sd-ship lane`). |
| lane entry | One pull request waiting or landing in the lane; a lane train lands several entries as one merge. |

Retired words: assignment (now build), Build press (now Build).

## Two flows, one spine

The spine is the **item**: one row in the local database and one screen on the
dashboard, with optional files in Git. A small code change can proceed without
creating an item or placeholder planning artifact.

**Research.** Sources, understanding, brief, decisions, handoff or publish. The
research kit lays out the repository; the item tracks what is open. You sit at
the end: external publish or filing is the one gate, and it is yours.

**Development.** Plan when warranted, then implement, test, review, push, and merge when authorized.
Merging needs `runner_merge: auto` on the repository row, for the runner and the assistant alike, and a fresh sole-operator check before each merge.
Without it, or an operator request for that merge, stop at pull-request-ready.

The loop proceeds within the approved scope and existing permissions.
Missing authority, unresolved scope, failed checks, or exhausted review allowance stops the affected operation.
Record the blocker and next supported action.
Do not replace required approval with a proposal that the user can veto afterward.
A step `sd.auto` covers needs no approval; `skills/_shared/references/decide-ask-record.md` names that class and what always asks.

## Where the rules are

Each heading below is one section of the dashboard's [Help](dashboard/sd_dashboard/v2/help.md),
which holds its rules in full. A skill that cites `WORKFLOW.md § <section>` finds
the section's summary here and its text there.

## Available controls

`sd task` and the dashboard edit rows directly, without a checkout.
The policies describe the loop, not an installed autonomous runner.
Full section: [Available controls](dashboard/sd_dashboard/v2/help.md#available-controls).

## Defaults

What runs without being asked: `sd-status` only reads, a local review runs before
every push, the required check runs on the exact head, and branch protection
requires pull requests with no required approvals.
Full section: [Defaults](dashboard/sd_dashboard/v2/help.md#defaults).

## Opt-in

What runs only when asked by name: a work item row, a `design.md` only for a change
that moves state in steps, a review pass beyond the table, and `sd-handoff`.
Full section: [Opt-in](dashboard/sd_dashboard/v2/help.md#opt-in).

## No-CI mode

A repository whose `repo.ci` is `local` runs no GitHub Actions:
`sd-check` runs on the machine and posts `sd/local-gate` on the head.
Full section: [No-CI mode](dashboard/sd_dashboard/v2/help.md#no-ci-mode).

## Reviews

Where adversarial review runs, and when a fix needs a fresh pass. The caps live in
[.claude/rules/sd-planning-adversarial-review.md](.claude/rules/sd-planning-adversarial-review.md).
Full section: [Reviews](dashboard/sd_dashboard/v2/help.md#reviews).

## Advisory

Copilot is an optional second review after the local one.
Full section: [Advisory](dashboard/sd_dashboard/v2/help.md#advisory).

## Never in a shared repository

A shared repository resolves to `guest` mode; the section lists what the pack refuses there.
Full section: [Never in a shared repository](dashboard/sd_dashboard/v2/help.md#never-in-a-shared-repository).

## The path for a change

From branch to merge, for a small change and for a planned one.
Take a newer default branch with a merge, never a rebase.
A branch stacked on a squash-merged base moves with `git rebase --onto` instead.
Full section: [The path for a change](dashboard/sd_dashboard/v2/help.md#the-path-for-a-change).

## Mutation checks

How to run a mutation check without Python reusing stale bytecode.
Full section: [Mutation checks](dashboard/sd_dashboard/v2/help.md#mutation-checks).

## Parallel work

One writer per checkout, readers fan out, one serial lane lands the work.
Builder caps, gate slots, the lane verbs and the hub's role are there.
Exception to one bundle per repository's grouping: an item naming dashboard state or lane code builds alone, as such bundles failed 3-8 review rounds each.
Full section: [Parallel work](dashboard/sd_dashboard/v2/help.md#parallel-work).

## Modes

`full`, `minimal` and `guest`: where planning artifacts go and what ships in each.
Full section: [Modes](dashboard/sd_dashboard/v2/help.md#modes).

## Providers

The provider registry maps roles to providers, and says how many local reviews a change asks.
Full section: [Providers](dashboard/sd_dashboard/v2/help.md#providers).

## Standing authorization

Every `sd.*` setting, what it does, its default and where it lives.
Full section: [Standing authorization](dashboard/sd_dashboard/v2/help.md#standing-authorization).

## Overrides

The keys the `CLAUDE.local.md` block carries; the pack reads no others.
Full section: [Overrides](dashboard/sd_dashboard/v2/help.md#overrides).

## This maintainer's defaults

For this maintainer's reviewer and report preferences, read the
sd-workflow checkout's [.claude/rules/sd-operator-defaults.md](.claude/rules/sd-operator-defaults.md).
Those instructions do not change executable gates or another operator's permissions.
