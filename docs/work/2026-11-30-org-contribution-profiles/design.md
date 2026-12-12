---
title: Org contribution profiles, as owner presets over the repo policy
created: 2026-11-30
item: sd:11308
---

# Design — org-contribution-profiles

The item's row holds status, progress and decisions; this page holds the shape.

## Problem

Each org works its own way: commit types, trailers, CI, reviewers,
tickets, fork or branch. The rules live in CLAUDE.md prose, so agents
forget them and commitlint or a maintainer refuses the PR.

Most of the data store exists. The `policy` declaration (sd:6715,
sd:7366, `lib/sd_pack/sd_repo_policy.py`) already holds `mode`, the acts
`commit|push|pr|merge`, `issues`, `review`, `commit_convention` (types,
aliases, body, footer, lengths) and `ci.provider` (`github`, `local`,
`jenkins`). `sd-ship lane enqueue` already runs `check_message`.

What is missing:

| Need (item text) | Today | Gap |
| --- | --- | --- |
| A preset per owner | a JSON file copied per row | no owner default; every row is a copy that drifts |
| `commit.types`, `body_required` | `commit_convention.types`, `body` | none |
| `Ref: {jira}` trailer | `footer` regex, typed per row | no template from `jira_project` |
| `Signed-off-by` (DCO) | none | no trailer list |
| Attribution / AI disclosure | operator rule in prose: none | no key |
| `ci: jenkins` | `policy.ci.provider` | the `repo.ci` column CHECK lacks it (dual write) |
| Review bots, then humans; Copilot on request | `review.bots`, `human`, `copilot` | no bot order |
| Tickets: jira, github, none | `issues` plus the `jira_project` column | none; Jira's assign-before-transition is prose |
| Merge: self, human approval, maintainer | `merge`, `review.human`, `mode` | none |
| Branch or fork, issue first, CLA, PR template | none | a `contribution` object |
| Detect from the repo | none | a reader that proposes values |

## Approach

One store: `repo.declarations.policy`. One owner default: a setting
row. No new table, column or file kind.

1. **Owner preset.** A setting row `policy.owner.<owner>` holds a
   policy object, with `<owner>` the GitHub owner from the row's
   remote. The effective policy is `DEFAULTS`, then the owner preset,
   then the row's own declaration, key by key (objects merge one
   level, as `_carried` does). `sd-db repo list` and the session line
   print the effective value and mark a key the row overrides.
   This reverses the 2026-10-29 ruling "no preset verb, no
   inheritance store" (sd:6715 design, note #34745), for this case
   only: operator ruling, note #98396. The owner is lower-cased with
   `-` read as `_`, as a setting key allows; a login that starts with
   a digit takes no preset. A preset that does not read, or that
   makes the merged policy invalid, refuses like an unread row.
   Slice 1 limited a preset to `commit_convention`. sd:12018 adds
   `issues`, `issues_scope`, `merge_method`, `runtime_data` and
   `test`: the library's readers of them take `repos.policy`, the row
   over its preset. `ci`, `merge`, `mode` and `review` stay out: the
   row's own text gives `repo.ci`, `runner_merge` and the baseline's
   approvals, and merge permission is one setting per repository.
2. **New keys**, each in `sd_repo_policy` with its validator:
   - `commit_convention.trailers`: a list of required trailer
     templates, `"Ref: {jira}"` or `"Signed-off-by: {author}"`.
     `{jira}` reads the item's Jira key, else the row's
     `jira_project`; `{author}` the git identity. It replaces a
     hand-typed `footer` regex for those two cases; `footer` stays.
   - `commit_convention.attribution`: `none` (the operator's default)
     or `allowed`. `none` refuses a `Co-Authored-By` or
     `Generated-with` line at enqueue.
   - `review.bot_order`: an ordered list of bot names; `sd-ship`
     waits on each in order before it asks `review.reviewers`.
   - `contribution`: `{"via": "branch"|"fork", "issue_first": bool,
     "cla": bool, "pr_template": path}`. `fork` pushes to the
     operator's fork and opens the PR across; `issue_first` refuses
     `pr` until the item has a `--ref github:` issue; `cla` holds the
     merge until the CLA check is green; `pr_template` is read into
     the body draft. CODEOWNERS is read live, never stored.
3. **`sd repo detect`** (in the checkout, or `sd -C <path> repo
   detect`: a command resolves its repository from cwd) reads `CONTRIBUTING.md`, the commitlint
   config, `Jenkinsfile`, the PR template, `CODEOWNERS` and DCO or CLA
   bot config, and prints a proposed policy object beside the
   effective one. It writes nothing; the operator applies it with
   `sd-db repo declare`. A verb under `sd repo`, not a new command.
4. **Enforcement** stays where it is: `check_message` at enqueue and
   merge, `sd-ship prepare` for review order, CI and contribution
   keys. Then list the CLAUDE.md lines each key replaces; sd:11282
   deletes them.

Rejected: a profile table (one more store for what a setting row
does); copying presets into every row (today's drift); inferring the
profile at run time without a stored value (a detect miss would change
behaviour silently).

## Non-goals

- Dropping `repo.runner_merge`, `repo.ci` or `jira_project`. The item
  says ask before any column goes; this design drops none.
- Managing Jenkins jobs; reading Jenkins results stays `sd-ship`'s
  existing jenkins wait.
- Writing a repository's hooks: an org repo owns its commitlint.

## Failure table

```
| Step | State moved | Failure | Recovery | Test |
| --- | --- | --- | --- | --- |
| Set owner preset | one setting row | invalid object | validator refuses; nothing written | test_owner_preset_refuses_unknown_key |
| Resolve effective policy | none | preset and row disagree | row wins key by key; an invalid merge refuses | test_a_repository_policy_overrides_its_owner_preset_key_by_key |
| Resolve, other owner | none | preset of another owner, or unreadable | no preset applies; unreadable refuses | test_another_owners_preset_and_an_unreadable_one |
| Enqueue check: types | none before push | docs: in a doc-only org | refused, names allowed types | test_an_owner_preset_refuses_a_type_it_does_not_list |
| Enqueue check: trailers | none before push | Ref or DCO line missing | refused, names the template | test_a_trailer_template_is_required_in_the_trailer_block |
| Enqueue check: attribution | none before push | Co-Authored-By under none | refused, names the line | test_attribution_none_refuses_a_co_author_or_generated_line |
| Merge: bot order | none | a bot never reviews the head | holds, names the bot | test_bot_order_waits_in_order |
| Merge: bot turn (sd:12420) | none | a bot reviews before the one it follows | holds, names it | test_bot_order_waits_in_order |
| Merge: out-of-turn bot (sd:12420) | none | a retry never asks for the new review | operator hold names the re-request | test_bot_order_waits_in_order |
| Prepare: out-of-turn Copilot (sd:12420) | Copilot receipt | its review counted as done | reads absent; explicit prepare asks again | test_an_out_of_turn_copilot_review_is_requested_again |
| Prepare: replacement pending (sd:12420) | none | a retry sends another Copilot request | reads pending; sends nothing | test_an_out_of_turn_copilot_review_is_requested_again |
| Merge: replacement pending (sd:12420) | none | hold asks the operator to request again | waits, retryable | test_an_out_of_turn_bot_with_a_review_requested_waits |
| Merge: human after bots (sd:12420) | none | approval before the last bot | not counted; holds | test_a_human_approval_before_the_last_bot_holds_the_merge |
| Prepare: fork remote | none | no remote, or several, names a pushable fork | refused before review and push | test_via_fork_pushes_to_the_fork_and_opens_the_pull_request_across |
| Prepare: fork push | fork branch | create lost after push | rerun finds the PR by fork:branch | test_via_fork_pushes_to_the_fork_and_opens_the_pull_request_across |
| Enqueue: fork | none | via: fork, the lane pushes to origin | refused before push | test_a_contribution_policy_refuses_before_the_lane_pushes |
| Prepare: issue_first | none | no github ref on item | refused before push | test_issue_first_needs_ref |
| Prepare: pr_template | none | heading missing, or template not committed | refused before push | test_pr_template_headings_are_kept_and_fork_is_refused |
| Merge: cla | none | CLA check red or absent | holds; never reads absent as green | test_cla_absent_is_not_green |
| Detect | none (prints only) | unreadable or odd config | names the file, proposes nothing for it | test_detect_reads_commitlint_types |
| Preset edit mid-lane | setting row | entry checked under old preset | merge re-reads the effective policy | test_merge_rereads_policy |
```

## Slices

1. **Owner preset and commit keys** (pack): setting row, effective
   policy, `trailers`, `attribution`, an example org preset in
   the tests. Leaves every machine working: no owner row exists until
   the operator writes one.
2. **Review order and contribution** (pack, sd:12016): `bot_order`,
   `contribution`, their `sd-ship prepare` and merge checks. Fork
   push is sd:12074: prepare pushes to the one remote naming a fork
   the token may push to; the lane still refuses `via: fork`.
3. **Detect** (pack): `sd repo detect`: sd:12017.
4. **Prose** (system): the CLAUDE.md lines the keys replace, under
   sd:11282.

## Acceptance criteria

- [x] Slice 1 test: in a repo whose owner preset declares types
  `feat fix doc chore pkg svc`, a branch commit `docs: x` is refused at
  enqueue, and the refusal lists the allowed types.
- [ ] Each failure-table test fails before its slice and passes after.
- [ ] A repo with no owner preset and no policy behaves as before: the
  pack suite passes with no fixture changed.
- [x] `sd repo detect` on a fixture with a commitlint config prints its
  types and writes no row (sd:12017).

## Risks

- An owner preset changes many rows at once. Accepted: `repo list`
  shows each row's effective value, and enqueue refuses loudly.
- A preset names an org's people and jobs; it stays in the database,
  never in the pack.
- Evidence binding: the CLA and bot waits read checks on the pushed
  head SHA, not the branch name.

## Questions

1. Owner-level inheritance as a setting row: yes (note #98396).
2. `sd repo detect` as a read-only verb under `sd repo`: yes (note #106459).
3. How the operator writes the preset row: the existing verb,
   `sd-db repo declare owner:LOGIN policy JSON|off`, and a Settings
   field per owner row (note #98662); built on sd:11412, which split
   slices 2 and 3 and the key widening off (note #105305).
