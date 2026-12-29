---
title: Installation
nav_order: 6
---

# Installation

How the pack is installed, what it writes, and which commands it carries.
[Configuration](configuration.md) holds its settings.

## Pack design

The pack renders its surfaces from `skills/` at install time. The previous version of
this pack copied roughly 56,000 lines of payload into every consuming
repository, kept those copies in sync through a release train, and needed a
plugin marketplace, a fleet registry, and a receipt protocol to do it. All of
that existed to solve a problem the pack had created for itself. The
replacement renders from `skills/` at install time, so there are no copies to
keep in sync, no versions to roll out, and nothing tracked in a repository that
the framework owns.

## Skill paths and intake

The split is not a ranking. A path says which skills are steps in one
sequence somebody actually runs, and that is what these three say.
`sd skill list` prints the date of each skill's last use, and `--usage`
adds its recorded uses; the weekly KISS audit lists the unused ones. A
skill in `contrib/` is one command away, and use is what moves it.

`sd skill review <name> --eval FILE` asks whether a skill's text beats the
bare model. FILE names a model and at least five distinct prompts, each with
patterns the answer must hold and must not. A script checks both answers; a tie
counts against the skill, and five prompts pass only when the skill wins all
five. It scores the answers recorded beside FILE and runs no model, unless
`--max-runs N` allows N paid runs for the missing ones.

`sd skill intake <GitHub URL>` judges an outside skill against the installed
set: its risk, its overlap with installed skills and its value, then a verdict
of install, fold or decline. It installs nothing until `--approve` names the
revision the report printed; the skill then lands in `contrib/` and records its
source URL and commit. `sd skill intake <name>` fetches that source again,
shows the diff and updates only on the same kind of approval.
`sd skill intake --track <repo URL>` adds a source repository to the tracked
list, one workflow database setting row (`skills.intake_repos`). Until that
row is first written, the list is read from the installed skills' Provenance,
the `skills` CLI's `~/.agents/.skill-lock.json`, and the GitHub origin of any
git checkout a user skill links into. `--refresh <repo URL>` judges each skill
there and lists the new and changed ones, each with its approval line; it
installs nothing. With `--apply` it also installs the new revision of each
installed skill whose verdict is install, and prints each one's rollback. `--untrack` stops tracking, and installed skills stay.
`--track <repo URL> --kind watch` watches a repository instead: it installs
nothing and gets one item to hold its notes. Its `--refresh` digests the
commits, tags and changed docs on the default branch since its pin; the
first refresh sets the pin. `--tracked` lists watch entries apart, as
`watched` in its JSON: `repos` holds skill sources only. Any `--track` writes a list still read from the
seed, so refresh records stick.
An install keeps the copy it replaced. `sd skill intake <name> --rollback`
shows the swap back to that copy, and `--approve` makes it; a second
rollback undoes the first. It refuses a locally edited copy, and a pack
skill git already holds: revert that commit through the lane. The intake
report and the rollback report list the pack skills whose Lineage or
Provenance names the same repository, with the commits that added it.

## What it writes on a machine

- `~/.claude/skills/sd-*/SKILL.md`
- `~/.codex/skills/sd-*/SKILL.md`
- `~/.claude/agents/sd-*.md` — `sd-slice-builder`'s
  frontmatter runs the `sd-builder-guard` hook by name, before Bash and at
  Stop, through the link below.
- `~/.local/bin/sd` and `~/.local/bin/sd-*` — one symlink per executable in
  `bin/` but the internal hooks below, which settings.json runs by their
  checkout path, so the commands resolve from any directory; `--bin-dir DIR`
  puts them elsewhere. `sd note`, `sd rules`, `sd size-report`,
  `sd pr-state`, `sd skill-adopt` and `sd status` are `sd` verbs; their old
  `sd-*` names are shims that run them. The installer never edits `PATH`:
  `--user` warns when the link
  directory is not on it, and `--status` says how many commands resolve.
- eight hook entries in `~/.claude/settings.json` — `SessionStart` for
  `sd-handoff-restore` (`startup`, `clear`) and `sd-session-trail`
  (`compact`, which prints the items, decisions and questions the session
  wrote, read back by its `CLAUDE_CODE_SESSION_ID`), `PreToolUse` and
  `UserPromptSubmit` for `sd-skill-use`, and `PreToolUse` on `Bash` and `mcp__github__issue_write`
  for `sd-issue-guard`, which decides by the target an `issue_write` call names: it
  denies an issue in a managed repository and points to `sd task add`, and
  asks the operator about an issue anywhere else; with `policy.issues`
  ask, it asks about an update of a managed repository's own issue too;
  `PreToolUse` on `Bash`, `Edit`, `Write`, `NotebookEdit`, `Read`,
  `Grep` and `Glob`, and
  `SessionEnd`, for `sd-session-beat`, which keeps the session's heartbeat
  row and the worktrees it holds (`sd builds dispatch --sessions`), and puts a
  teammate's `agent_id` in front of each of its Bash calls that runs `sd`,
  so its notes leave its lead's trail;
  `Stop`, for `sd-session-threads`: while `sd.auto` names `threads`, it tells a
  session that called a writing tool to file its open threads before it stops,
  at most once in 30 minutes. It is silent for a subagent, a teammate, a builder,
  a scheduled run and a `claude -p` run, and with the key unset it reads the
  config file and exits.
  `bin/sd_install.py`'s `HOOK_SPECS` is the one list; this
  line describes it and does not govern it.
- one line — `CLAUDE.local.md` — in the global git excludes

## What it writes in a repository

What it writes in a repository: nothing at machine-scope install. Everything
below is written by something you invoke against that repository, and nothing
else is. Its executables write these paths, and no others:

- `CLAUDE.local.md` — per-repo configuration, from `python3 bin/sd_install.py --repo`.
  The same command writes the database row and the privacy patterns, outside the repository; see Installer modes.
  Untracked by way of that one excludes line, and that command refuses outright
  if `CLAUDE.local.md` turns out to be tracked, rather than edit a file under
  version control.
- `.github/workflows/sd-review-route.yml` — the routing lane, from `sd-review
  setup-github`. **Tracked.** A `repo.ci = local` repository gets none; see
  WORKFLOW.md § No-CI mode. `--remove` deletes the workflow and its Dependabot guard.
- The fleet stamp, from `sd fleet stamp`: workflows, a `.gitignore` line,
  `AGENTS.md` with a one-line `CLAUDE.md` and a Claude Code settings
  baseline for many repositories at once. Tracked.
  See [Advanced: many repositories](advanced.md).
- `build/` — HTML from the research plugin's `sd-research-kit render`, into the research repository you
  are standing in. Gitignored.
- `CLAUDE.md` — the research-repo standard in short form, from `sd-research-kit
  init-claude-md`, into a research repository that has none. Tracked. Written
  once: the verb refuses if a copy is already there, and there is no re-sync
  verb, because a repo may state parts of the template differently on purpose.
  From then on `sd-research-kit review` reports where the copy and
  the plugin's template disagree, and the repo's own
  `## Local overrides of the shared template` section records the disagreements
  that are deliberate. The same verb lays the per-path sections as scoped
  rules in that research repository's own `.claude/rules/`.

Every other skill either edits documents that are already yours or reads only.

Everything else the pack writes lands outside the repository entirely.

## Platforms it does not render to

Agents render to Claude only. Codex agent TOML translation remains outside this installer's scope.
The Codex skill metadata adapter does not change that boundary.
The limit is a test, not
a note: `tests/test_sd_agents.py` asserts nothing lands in `~/.codex/agents`.
The pack neither renders there nor removes what it finds there; what the test
guarantees is that the installer writes nothing, not that the directory is
absent. The skills that name an agent make the delegation optional,
so a Codex session runs those passes inline rather than losing them.

Antigravity is deliberately not rendered. Its skill format is byte-identical
to Claude's, but which of three candidate roots `agy` actually loads is
unresolved, and rendering into the wrong one would produce surfaces that appear
installed and never load — worse than absent, because nothing would report them
missing. Zero or all, never partial, is the rule; what the test asserts today
is the zero half of it — no `sd-*` under any of the three candidate roots —
because P1 has not passed and there is no all half to check yet.

## Installer modes

If the installer refuses, its message is in [Troubleshooting](troubleshooting.md#install-and-commands).

- `python3 bin/sd_install.py --user`: Render skills and link commands into `~/.local/bin`; use `--bin-dir DIR` for another directory
- `python3 bin/sd_install.py --status`: Report installed source and drift without failing on drift
- `python3 bin/sd_install.py --verify --json`: Read-only: fail on receipt, source, rendered-file, command-resolution, or bounded help-probe errors
- `python3 bin/sd_install.py --pull`: Fast-forward the clean serving checkout on `main`, then render
- `python3 bin/sd_install.py --serve`: In the serving tree, render it; elsewhere, clone the tree if it is missing, detach it at this checkout's `HEAD` and run its `make setup`; `make setup` runs this
- `python3 bin/sd_install.py --uninstall`: Remove receipt-owned renders, hooks, and command links; preserve modified files and retargeted links
- `python3 bin/sd_install.py --solo [PATH]`: One machine, one command: `--user`, the workflow database (and `--repo` for PATH), and the dashboard's local config. A new install starts with every built-in plugin off. It refuses on a satellite and adds no scheduled job.
- `python3 bin/sd_install.py --jobs on|off`: Remove, or on macOS load, two launchd jobs: `sd builds dispatch` every 2 minutes and `sd-ship lane run` every 5.
  They need no other repository, and log to `~/.local/state/sd/jobs/`. They hold no token: sign in with `gh auth login` and in the builder's CLI first. `on` refuses, naming the job, while another launchd job runs either command; `--uninstall` turns them off first.
- `python3 bin/sd_install.py --repo [PATH]`: Set one repository up, in order; a second run changes nothing:
  - Write the marked block into `CLAUDE.local.md` of the checkout `PATH` is in, and ask which reviewers may see the code.
  - Create the workflow database if there is none, and register the checkout or refresh its row's remote. It never migrates an existing database.
    An origin that now names another repository leaves the row as it is, and the run names the command that re-registers it.
  - Start the privacy-pattern file with your home directory, if it is absent or holds no pattern.
  - Offer to protect the branch pull requests target, `policy.base` or else GitHub's default, if nothing protects it. A yes sets the row's `ci` to local, creates the rule and marks the row managed.
    No terminal or any other answer changes nothing, and a rule that exists is never rewritten.
    It makes no offer where `sd-ship merge` would refuse the repository, and a rule GitHub refuses puts the row's `ci` back.
  - On macOS, offer the sandbox for unattended builders while `sd.builder_sandbox` is unset; see [Builder sandbox](configuration.md#builder-sandbox). No terminal leaves it unset, which is off.
  - List all that review and ship still lack, each with its fix. It exits 1 only when a step failed.

`--verify` runs no provider, meter, database migration, or installation operation.
It resolves every executable through the current `PATH` and rejects commands from another checkout.
Relative or empty `PATH` entries fail verification before help probes run.
It runs only `sd --help`, `sd-review --help`, and `sd-ship --help`, with five-second limits.
Other commands receive interpreter and resolution checks, but remain explicitly unsmoked.
Verification requires the receipt's clean source commit; staged source changes are not an installed verification pass.

`--dry-run` prints what any of them would do and writes nothing. `--home DIR`
installs into a scratch directory instead of `$HOME`, which is how the tests
drive it. `--bin-dir DIR` links the commands somewhere other than
`~/.local/bin`, and the receipt remembers the directory, so a later `--user`
or `--pull` without the flag links there again; a link already pointing into
this checkout is kept as it is, and anything else at a link's path makes
`--user` refuse by name and write nothing.

If you commit to this checkout, `make hooks` arms the pre-commit tier: it
links `.git/hooks/pre-commit` to the tracked `hooks/pre-commit`, which runs
Ruff over the staged Python and the two whole-tree test passes
(`tests.test_code_health`, `tests.test_doc_citations`) in about five seconds
and prints its own wall time against the budget its header states.
`SD_SKIP_HOOKS=1 git commit` skips it with a notice. The target also links
`.git/hooks/commit-msg` to `hooks/commit-msg`, which refuses a `Delivers:`,
`Closes:`, `Item:` or `Needed-by:` line that git will not read as a trailer;
`SD_SKIP_HOOKS` does not skip it. The hook is one per
clone: the link sits in the clone's common `.git/hooks`, its target is the
relative `../../hooks/pre-commit`, so it reads the main checkout's tracked
file and every linked worktree shares it, whichever worktree ran `make
hooks`; the target replaces a dangling link and refuses anything else already at that path; it never
sets `core.hooksPath` and refuses to run while one is set, since git would
then place the link under that directory, and the directory is not
`.githooks/`, because those two are the retired gate stack's signatures.
This is
a setting of the clone, not a render, so `--user` does not make it and
`--uninstall` does not remove it; `bin/sd_install.py` is unchanged, and folding
the hook into `--user` is the owner's call.

## Codex invocation metadata

Use `$sd-review`, `$sd-ship`, or another installed skill name in Codex.
Codex CLI also provides `/skills`; installed skills are not individual `/sd-*` commands.
Restart Codex if updated skills do not appear.
See OpenAI skill documentation.
The current architecture states how the installer
translates invocation metadata for Codex.

## What it owns, and what it will not touch

The receipt at `~/.local/state/sd-ai-command-pack/installed.json` records every
path the installer owns: written by it, or an existing link to this checkout it
adopted. A render row carries the digest of what it wrote, and a link row the
target the link points at. That single fact is what makes the
rest safe:

- A surface you rename or retire in `skills/` — or move to `contrib/` —
  disappears from every platform on the next `--user`, because the receipt
  knows the old path was ours.
- A rendered file you have since edited by hand is kept and reported, never
  silently deleted.
- A stale path it could not remove stays in the receipt, so the next `--user`
  tries again.
- `--uninstall` removes those paths and nothing else. A recorded link that no
  longer points into this checkout is left and reported, a link the receipt
  never named is never touched, and the link directory stays. The global
  excludes line and any `CLAUDE.local.md` blocks are left alone; they are yours.
- If the receipt will not parse, it grants no delete authority at all — the
  installer converges forward and removes nothing it cannot account for.

## Commands in detail

There are five named surfaces, all commands.
All platforms preserve Markdown bodies.
Codex invocation metadata uses the adapter.
Each surface has one `SKILL.md` file under `skills/` or `contrib/`.
That file is both the installed artifact and its documentation.

`skills/` and `contrib/` also hold the skills these commands draw on —
knowledge and procedure with no standing side-effect authority, loaded when
relevant rather than invoked. They are not listed here: `sd skill list`
reads both roots, which are the only two inventories that cannot go stale.

`sd-handoff` is the named surface in `contrib/`.
The default installer skips it until `sd skill promote` puts it on a path.
It remains a command because it authorizes side effects.
Each of the five commands sets `disable-model-invocation`.
Every other surface omits that marker.

Runs as identifies the execution form.
`bin/` means the pack ships an executable entry point.
`tests/test_skill_frontmatter.py` checks each claim against the filesystem.

## Maintaining in detail

This repository has `repo.ci = local`: it carries no GitHub Actions workflow.
`sd-ship merge` runs `sd-check` (here `make precheck`, then `make check`) in a fresh worktree and
posts the result as the `sd/local-gate` status on the head commit. The gate
reads `sd_db` from the worktree's own `lib/`.
`sd-ship prepare` checks the public pull request body against the privacy patterns with `sd-docs-lint --body-only`.
WORKFLOW.md "No-CI mode" describes the gate.

`main` is protected by a repository ruleset named `main`, which targets the default
branch and has no bypass actors. Its rules block deletion and non-fast-forward
pushes, require a pull request with no required approvals, and require the strict
`sd/local-gate` status check.
The pack's `status` declaration accepts one gap, `reviews`: the approval count is 0
because the sole maintainer cannot approve their own pull request. `sd-ship merge`
reads the protection object before it reads the pull request's checks and
refuses a missing or weaker one (`lib/sd_pack/sd_ship_remote.py`, `gate()`). The
object is the classic one or, when classic answers 404, the branch's active
rulesets reduced to the same shape (`lib/sd_pack/sd_protection.py`); this repository
answers with the ruleset. An `unprotected`
entry in that file is the documented way to accept a branch without
protection; `WORKFLOW.md` describes how the merge gate honours it.

Installer coverage is gated at 100% line and branch. The gate enumerates its
subject from git rather than matching a glob, and declares a statement floor, so
neither adding an unmeasured module nor gutting the measured one can report
green. See `.github/scripts/check-installer-coverage.py`, whose docstring explains
why the floor counts statements and not files.

- `.venv/bin/python .github/scripts/check-installer-coverage.py`

`make test` runs the suite through `.github/scripts/run-tests.py`, one shard per
module. Its log ends with the ten slowest shards and the ten slowest tests.
