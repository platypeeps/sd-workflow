# SD AI Command Pack

[![Python](https://img.shields.io/badge/Python-3.14%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Tests](https://img.shields.io/badge/tests-unittest-2E7D32)](#verify)
[![License: MIT](https://img.shields.io/github/license/platypeeps/sd-workflow)](LICENSE)
[![Source](https://img.shields.io/badge/source-GitHub-181717?logo=github)](https://github.com/platypeeps/sd-workflow)

## Quick start, one machine

Prerequisites:

- macOS. The pack is built and tested there; its scheduled jobs run under launchd.
- Python 3.15, as `python3` on `PATH`: the version the tests run on. `requires-python` allows 3.14 or later.
- Git 2.31 or later.
- The GitHub CLI, `gh`, signed in with `gh auth login`: `sd-ship` opens and merges pull requests through it.
- The Codex CLI with `OPENAI_API_KEY` set: Codex is the first reviewer in `providers.yaml`,
  and a change is never reviewed by the tool that wrote it.
- A Git repository of yours with a `make check` target: `sd-check` runs it.
- To ship, that repository's `origin` on github.com, which your `gh` login can administer.
  `sd-ship` refuses any other origin, and merge refuses a repository you do not administer.
- To merge, branch protection on its default branch that requires pull requests, current CI and up-to-date branches.
  Merge refuses an unprotected branch; [WORKFLOW.md § Defaults](dashboard/sd_dashboard/v2/help.md#defaults) names the one accepted gap.
- Tailscale only when a second machine joins; one machine needs none.

The block below works through `sd-check` without `gh`, Codex or an `origin`; only shipping needs them.

Run these in one shell. Replace `my-project` with your repository:

```bash
git clone https://github.com/platypeeps/sd-workflow "$HOME/sd-workflow"
cd "$HOME/sd-workflow"
python3 bin/sd_install.py --user
python3 bin/sd_install.py --repo "$HOME/repos/my-project"
export PATH="$HOME/.local/bin:$PATH"
sd db init
cd "$HOME/repos/my-project"
sd db repo add "$PWD"
sd task add "My first task" --priority 2
sd-check
```

`sd db init` creates the workflow database; every `sd` command needs it.
`--repo` writes the untracked `CLAUDE.local.md` block and asks which reviewers may see the code.
`sd db repo add` registers the checkout, so the task belongs to it.
`--user` links each command into `~/.local/bin`; add the `export` line to your shell profile to keep them on `PATH`.

`sd-check` and `sd-review` also run from the clone alone, with no `--user` and no database: in the clone, run
`python3 bin/sd_install.py --repo "$HOME/repos/my-project" --reviewers codex` once, then `bin/sd-check -C "$HOME/repos/my-project"` and `bin/sd-review -C "$HOME/repos/my-project"`.
With no registry on the machine, the review reads the clone's `providers.yaml`; without `--reviewers` or a machine-wide consent, nobody receives the diff.

A pull request body is public, so before the first ship say what one must never hold.
No setup step writes this file, and prepare refuses to publish without it, or with one that holds no pattern.
This starts it with your home directory, each regular-expression character in it escaped; add one extended regular expression per line for each host, name or
address that is private to you.
It writes where prepare reads, `privacy-patterns` in `$SYSTEM_TOOLS_CONFIG`, else in `${XDG_CONFIG_HOME:-~/.config}/system`; if you set `sd.privacy_patterns`, write that file instead:

```bash
f="${SYSTEM_TOOLS_CONFIG:-${XDG_CONFIG_HOME:-$HOME/.config}/system}/privacy-patterns"
mkdir -p "$(dirname "$f")"
[ ! -s "$f" ] || [ -z "$(tail -c 1 "$f")" ] || echo >> "$f"  # end an unterminated last rule
printf '%s\n' "$HOME" | sed 's/[][\.*^$+?(){}|]/\\&/g' >> "$f"
```

To ship, commit on a branch, then run `sd-ship prepare --item N --deliver --title "<title>"`
and `sd-ship merge --item N --expected-head <sha> --manual`, where `N` is the task's number
and `<sha>` the branch head that prepare pushed.
Prepare reviews the change, pushes the branch and opens the pull request.
`<title>` is the pull request's title, such as `feat: my first task`; a branch of two or more commits needs it.
`--manual` is your authorization to merge; every merge by hand needs it.
Every setting is in [WORKFLOW.md § Standing authorization](WORKFLOW.md#standing-authorization).
`tests/test_quick_start.py` runs the block above in a fresh home, and both `sd-ship` commands on a two-commit branch against a fixture remote.

## Overview

One repository, one prefix, one machine-scope install. The pack renders its
`sd-*` surfaces into the AI tools installed on a machine and gets out of the
way. `sd --help` and `sd skill list` enumerate the installed commands and skills. It
does not install anything into the repositories you work in.

What renders is what a path names. `skills/paths.json` describes three
pipelines — **research**, claims to a verdict ledger; **development**, check to
review to ship; **act**, brief to draft to send — and the installer writes
exactly the skills those paths name. Every other skill lives in `contrib/`: in
this repository, versioned, documented, and not installed. `sd skill try
<name>` installs one for thirty days and writes down when it started; if
nothing used it by then, the next install run removes it and says so.

A repository can extend the framework from the other side. `sd plugin add`
registers a **domain pack** — its own manifest, its own `<prefix>-*` skills, its
own rows — and three exist today. What a manifest may declare, and what the
other halves are, is in [domain packs](docs/domain-packs.md).

What the installer writes on a machine and in a repository, the three modes,
and the platforms it does not render to are in the dashboard's
[Help](dashboard/sd_dashboard/v2/help.md#what-it-writes-on-a-machine).

## Standing operator authorization

The pack supports standing permission across consuming repositories. Installation grants no permission for a new user.
After that operator explicitly grants permission, record it:

```sh
sd config set sd.external_reviews configured
bin/sd db repo runner-merge <path> auto
```

Merge permission is one setting, `repo.runner_merge` on the repository row; the runner and the assistant both read it.
Every `sd.*` setting, what it does and its default, is listed once, in
[WORKFLOW.md § Standing authorization](WORKFLOW.md#standing-authorization).
`sd config get`, `list`, and `unset` inspect or remove settings. No personal grant ships in this repository.
`sd-ship lane --help` and `sd gate --help` cover the merge lane and the gate queue.

## Daily workflow

The dashboard and CLI use the same `sd_db` operations from this pack's `lib/`.
Capture a task without a checkout or planning document:

```bash
sd task add "Investigate the delayed pipeline" --priority 1
sd today
sd task status 42 in_progress
sd task note 42 "Reproduced with the staging input"
sd task status 42 done
```

Closing a task with its commit, repeating tasks, references, the backlog,
repository work, writing and jobs are in the dashboard's
[Help](dashboard/sd_dashboard/v2/help.md#daily-workflow-in-detail).

Parallel sessions and workers follow [Parallel work](dashboard/sd_dashboard/v2/help.md#parallel-work):
one writer per checkout, read-only fan-out, one merge lane, and a budget on
every worker.

The dashboard lives in this repository's `dashboard/`; its
[README](dashboard/README.md) covers installing it. It binds to loopback; remote access requires
an explicitly configured private HTTPS front door and operator identity.

## Install

```bash
git clone https://github.com/platypeeps/sd-workflow
cd sd-workflow
python3 bin/sd_install.py --user
```

The checkout you install from is the serving checkout: every rendered surface is
a copy of what is in it at that moment. Keep it on a clean `main` and update
with `--pull`, which fast-forwards and re-renders in one step and refuses to run
off `main` or over uncommitted changes.

A second checkout can serve the commands while you work in the first:
see [Advanced: a dedicated serving tree](docs/advanced.md#a-dedicated-serving-tree).

Every installer mode, the pre-commit hooks and what the installer owns are in the dashboard's
[Help](dashboard/sd_dashboard/v2/help.md#installer-modes).

## Commands

Each is one `SKILL.md` under `skills/` or `contrib/`; the dashboard's [Help](dashboard/sd_dashboard/v2/help.md#commands-in-detail) says how they render.

| Command | Runs as | Purpose |
|---|---|---|
| `sd-check` | `bin/` | Deterministic runner over the repo's own entrypoints |
| `sd-review` | `bin/` | Local review on the exact diff; findings dispositioned locally, never posted |
| `sd-ship` | `bin/` | Review committed work, prepare its PR, verify merge authority, and reconcile delivery |
| `sd-status` | `bin/` | Read-only: derived status, open PRs, branch-protection gaps and the states this repo accepts (its `status` declaration) |
| `sd-handoff` | `bin/` | Write the local session packet for this directory; `/clear` restores it |

### Which skill answers what

Type the command, or say the phrase; each skill's description says what it is not for.
Plain "status", "review" and "ship it" belong to no skill: Claude Code's own `/review` and `/ship`
answer those, and `/ship` pushes outside the merge lane, so type `/sd-ship`.

| Skill | Type or say | Not for |
|---|---|---|
| `/sd-next` | "status across all repos", "what next", "grill", "triage", "park review", "machine health", "open threads", "check open PRs" | one repository's status |
| `/sd-status` | `/sd-status`, `/sd-status deep` | status across all repos |
| `/sd-check` | `/sd-check` | reviewing a diff, machine health |
| `/sd-review` | `/sd-review` | a GitHub pull request, Claude Code's `/code-review`, research documents |
| `/sd-ship` | `/sd-ship`, `/sd-ship open-prs` | uncommitted or unreviewed work |
| `/sd-fact-check` | "fact-check this draft" | open research on a new question |
| `/sd-humanizer` | "humanize this" | checking whether claims are true |

`sd-research` ("research this"), `sd-research-repo` ("review my research repos") and
`sd-research-kit` ship with the research plugin; `sd plugin list` shows whether it is registered.

## Verify

```bash
make setup   # once; outside a linked worktree it also refreshes the serving tree
make check   # test + lint + audit + docs-lint
make precheck   # lint + the always-run test modules, about a minute
```

The local gate, branch protection and the coverage gates are in the dashboard's
[Help](dashboard/sd_dashboard/v2/help.md#maintaining-in-detail).
The [current architecture](docs/current-architecture.md) describes the design.

## License

MIT. See [LICENSE](LICENSE).
