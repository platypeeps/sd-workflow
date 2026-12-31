# SD AI Command Pack

[![Python](https://img.shields.io/badge/Python-3.14%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Tests](https://img.shields.io/badge/tests-unittest-2E7D32)](#verify)
[![License: MIT](https://img.shields.io/github/license/platypeeps/sd-workflow)](LICENSE)
[![Source](https://img.shields.io/badge/source-GitHub-181717?logo=github)](https://github.com/platypeeps/sd-workflow)

## Try it, or install it

Look at the dashboard with sample data. It installs nothing, and Ctrl-C removes everything it made:

```bash
curl -fsSL https://raw.githubusercontent.com/platypeeps/sd-workflow/main/install.sh | sh -s -- --sample
```

Install the commands, the workflow database and the dashboard into `~/sd-workflow`:

```bash
curl -fsSL https://raw.githubusercontent.com/platypeeps/sd-workflow/main/install.sh | sh
```

[docs/quickstart.md](docs/quickstart.md) says what each line does.

## Quick start, one machine

The first win is a review of your own code. It needs these, and no GitHub login, `origin` or installed command:

- macOS. The pack is built and tested there; its scheduled jobs run under launchd.
- Python 3.15, as `python3` on `PATH`: the version the tests run on. `requires-python` allows 3.14 or later.
- Git 2.31 or later.
- One reviewer CLI. The Codex CLI, signed in to a ChatGPT plan with `codex login`, is the first in `providers.yaml`;
  any other reviewer that file lists serves in its place. A change is never reviewed by the tool that wrote it.
- A Git repository of yours with a commit, and a change you have not committed.

Replace `my-project` with your repository, and `codex` with your reviewer:

```bash
git clone https://github.com/platypeeps/sd-workflow "$HOME/sd-workflow"
cd "$HOME/sd-workflow"
python3 bin/sd_install.py --repo "$HOME/repos/my-project" --reviewers codex
bin/sd-review -C "$HOME/repos/my-project"
```

`sd-review` sends the change to the reviewer and prints its findings; nothing is posted, and exit 1 means a finding blocks.
`--reviewers` is your permission for that reviewer to read this repository's diff; without it or a machine-wide consent, nobody receives it.
With no registry on the machine, the review reads the clone's `providers.yaml`.

For the commands, the workflow database and the dashboard in one step, run `python3 bin/sd_install.py --solo`; [docs/quickstart.md](docs/quickstart.md) walks through it.
`--repo` also creates the workflow database and registers the checkout.
It asks before it turns on branch protection, and ends with one list of what review and ship still lack, each with its fix.
On macOS it also offers to run unattended builders in the sandbox, which is off by default.
Supply what it lists, then run it again: a second run changes nothing that is already set.

### Tasks, checks and shipping

This block installs the commands and works through `sd-check`, which runs your repository's `make check` target,
without `gh` or an `origin`. Run it in one shell:

```bash
cd "$HOME/sd-workflow"
python3 bin/sd_install.py --user
export PATH="$HOME/.local/bin:$PATH"
cd "$HOME/repos/my-project"
sd task add "My first task" --priority 2
sd-check
```

`--user` links each command into `~/.local/bin`; add the `export` line to your shell profile to keep them on `PATH`.

Only shipping needs these:

- The GitHub CLI, `gh`, signed in with `gh auth login`: `sd-ship` opens and merges pull requests through it.
- That repository's `origin` on github.com, not a fork, which your `gh` login can administer.
  A login that can only push merges where the repository row says `runner_merge` `auto`, never with `--manual`.
- To merge, branch protection on its default branch that requires pull requests, current CI and up-to-date branches.
  Merge refuses an unprotected branch; [WORKFLOW.md § Defaults](docs/configuration.md#defaults) names the one accepted gap.
- Tailscale only when a second machine joins; one machine needs none.

A pull request body is public, and prepare refuses to publish without a privacy-pattern file.
`--repo` starts that file with your home directory and names it; add one extended regular expression per line
for each other host, name or address that is private to you.

To ship, commit on a branch, then run `sd-ship prepare --item N --deliver --title "<title>"`
and `sd-ship merge --item N --expected-head <sha> --manual`, where `N` is the task's number
and `<sha>` the branch head that prepare pushed.
Prepare reviews the change, pushes the branch and opens the pull request.
`<title>` is the pull request's title, such as `feat: my first task`; a branch of two or more commits needs it.
`--manual` is your authorization to merge; every merge by hand needs it.
Every setting is in [WORKFLOW.md § Standing authorization](WORKFLOW.md#standing-authorization).
`tests/test_quick_start.py` runs both blocks above in a fresh home, with a stand-in reviewer, and both `sd-ship` commands on a two-commit branch against a fixture remote.

## Overview

One repository, one prefix, one machine-scope install. The pack renders its
`sd-*` surfaces into the AI tools installed on a machine and gets out of the
way. `sd --help` and `sd skill list` enumerate the installed commands and skills. It
does not install anything into the repositories you work in.

What renders is what a path names. `skills/paths.json` describes three
pipelines — **research**, claims to a verdict ledger; **development**, check to
review to ship; **act**, brief to draft to send — and the installer writes
exactly the skills those paths name. Every other skill lives in `contrib/`: in
this repository, versioned, documented, and not installed. `sd skill promote
<name> --path <path>` files the task that moves one onto a path.

A repository can extend the framework from the other side. `sd plugin add`
registers a **domain pack** — its own manifest, its own `<prefix>-*` skills, its
own rows — and three exist today. What a manifest may declare, and what the
other halves are, is in [domain packs](docs/domain-packs.md).

What the installer writes on a machine and in a repository, the three modes,
and the platforms it does not render to are in the
[installation page](docs/installation.md#what-it-writes-on-a-machine).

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
repository work, writing and jobs are in the
[tasks page](docs/tasks.md#daily-workflow-in-detail).

Parallel sessions and workers follow [Parallel work](docs/current-architecture.md#parallel-work):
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

### Update, and undo an update

Run these in the serving checkout. Update:

```bash
python3 bin/sd_install.py --pull
```

Undo it, back to the commit `main` stood at before that update:

```bash
git switch --detach 'main@{1}' && python3 bin/sd_install.py --user
```

It moves no branch, so no commit is lost, and it stops when it would overwrite an uncommitted edit.
Git prints the commit it went to; `git reflog main` lists the older ones, when you want another.
To update again, run `git switch main`, then the update.
Undo moves the code, never the workflow database: when the update came with a database migration,
the older code refuses the newer database and says so.
Run `sd db backup` before `sd db migrate`, so that `sd db restore` can go back too.
A dedicated serving tree has its own [roll back](docs/advanced.md#a-dedicated-serving-tree).

Every installer mode, the pre-commit hooks and what the installer owns are in the
[installation page](docs/installation.md#installer-modes).

## What the pack uses from the system repository

The `system` repository holds one operator's machine tools. The pack looks for its checkout at
`SYSTEM_TOOLS_ROOT`, else `~/repos/system`. The quick start needs none of it.

- **Solo**: one machine needs it, once builds or the merge lane run unattended.
- **Full only**: only a hub with satellite machines needs it.
- **Optional**: without it one view, action or message is missing and the rest works.

| Dependency | What the pack uses it for | Pack files that use it | Class |
|---|---|---|---|
| `local-cron-jobs` | launchd starts `sd builds dispatch`, `sd-ship lane run`, `sd db backup` and `sd shadow sync`; `bin/sd_install.py --jobs on` loads the first two without it | `lib/sd_db/operations.py`, `lib/sd_db/config.py`, `dashboard/collectors.py`, `dashboard/sd_dashboard/builds.py`, `dashboard/sd_dashboard/run_actions.py` | Solo |
| `local-leak-guard` | A build for a public repository scans its commits for private values, and stops when the scan cannot run | `lib/sd_db/build_run_base.py`, `lib/sd_db/build_run_lane.py`, `lib/sd_pack/sd_operations.py`, `dashboard/sd_dashboard/issue_filing.py` | Solo |
| `local-repo-sync`, `refresh` | Moves the serving checkout after a merge; auto-pickup turns off when it fails | `lib/sd_db/build_run_base.py`, `lib/sd_db/build_run_lane.py`, `lib/sd_pack/sd_ship_hotfix.py`, `dashboard/sd_dashboard/now_screen.py`, `dashboard/sd_dashboard/fix_session.py` | Solo |
| `local-repo-sync`, `follow` | A satellite follows the hub's pins and answers its refresh and tile requests | `lib/sd_db/follow.py`, `lib/sd_db/satellite.py`, `dashboard/sd_dashboard/management_screen.py`, `dashboard/sd_dashboard/place_tiles.py` | Full only |
| `local-machine-setup`, satellite stage | Installs a satellite's hub connection | `lib/sd_db/satellite.py` | Full only |
| `local-machine-setup`, `doctor` and `candidates` | Machines' doctor, ports and containers | `dashboard/collectors.py`, `dashboard/sd_dashboard/health_collectors.py`, `dashboard/sd_dashboard/run_actions.py` | Optional |
| `st_secret` in its shell library | Reads a secret that no environment variable holds | `lib/sd_db/config.py`, `dashboard/dashboard.sh` | Optional |
| `local-notify` | Sends an alert, found as `SD_NOTIFY` or `notify` on `PATH` | `lib/sd_pack/sd_db_verbs.py`, `lib/sd_pack/sd_operations.py` | Optional |
| `local-agent-meter`, over `cswap` | Plan usage: the share of each provider's rate window | `lib/sd_db/meter.py`, `dashboard/sd_dashboard/usage_screen.py`, `dashboard/sd_dashboard/metrics_screen.py`, `dashboard/sd_dashboard/health_screen.py` | Optional |
| `local-herdr` | Opens a Fix session in a terminal | `dashboard/sd_dashboard/fix_session.py`, `dashboard/sd_dashboard/active_sessions.py` | Optional |
| `local-adversarial-gate` | Adversarial review of a brief or a piece | `dashboard/sd_dashboard/adversarial.py`, `lib/sd_pack/sd_writing.py` | Optional |
| `local-mail-intake` | Mail threads, and the workspace-mcp client the plugins use | `dashboard/sd_dashboard/notes_screen.py`, `dashboard/sd_dashboard/runtime.py` | Optional |
| `local-shared-upload` | Signs an upload link | `dashboard/sd_dashboard/upload_link.py` | Optional |

To check a row, run `git grep -l <dependency>`.

## Commands

Each is one `SKILL.md` under `skills/` or `contrib/`; the [installation page](docs/installation.md#commands-in-detail) says how they render.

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

The local gate, branch protection and the coverage gates are in the
[installation page](docs/installation.md#maintaining-in-detail).
The [current architecture](docs/current-architecture.md) describes the design.

## License

MIT. See [LICENSE](LICENSE).
