---
title: Quick start
nav_order: 2
---

# Quick start: one machine

## Look first, install nothing

```bash
curl -fsSL https://raw.githubusercontent.com/platypeeps/sd-workflow/main/install.sh | sh -s -- --sample
```

It clones the pack into a temporary folder and serves the dashboard there, with sample tasks.
Open the address that it prints. You can file, edit and close tasks; a control that would start a job is off.
Press **Run step 1** at the top of a page to take one task to its merge, in five steps.
The walk runs the real `sd-check`, `sd-review` and `sd-ship`; a stand-in answers for the reviewer and for GitHub.
It never opens your own database. Ctrl-C stops it and removes everything it made.
In a clone, `dashboard/dashboard.sh serve --sample` does the same.

## Install

```bash
curl -fsSL https://raw.githubusercontent.com/platypeeps/sd-workflow/main/install.sh | sh
```

This line clones the pack into `~/sd-workflow` and sets up a machine that stands alone.
You end with the commands installed, a workflow database and a dashboard in the browser.
The command adds no scheduled job and no backup; the last section names the later step for each.

## Before you start

- macOS. The pack is built and tested there.
- Python 3.14 or newer, as `python3` on `PATH`. The tests run on 3.15.
- Git 2.31 or newer, on `PATH`.

Two more tools are not needed yet. The command names each one that it does not find:

- `gh`, the GitHub CLI, signed in with `gh auth login`. Only shipping a change needs it.
- A reviewer CLI, such as `codex`. Any reviewer that `providers.yaml` lists will do.

## The steps by hand

`install.sh` is short; read it before you run it, or type what it runs:

```bash
git clone https://github.com/platypeeps/sd-workflow "$HOME/sd-workflow"
cd "$HOME/sd-workflow"
python3 bin/sd_install.py --solo
```

The install line takes no repository. By hand, name one to set it up in the same run:

```bash
python3 bin/sd_install.py --solo ~/code/my-repo --reviewers codex
```

`--reviewers` is your permission for that reviewer to read the repository's diff.
Add `--dry-run` to print what would happen and write nothing.

## What it does

The checks run first, so a failed check writes nothing.

1. It checks that `python3` is 3.14 or newer. The install line also looks for a newer Python under another name,
   and prints the line that makes it `python3`.
2. It checks that `git` is on `PATH`.
3. It refuses on a satellite: a machine whose `~/.config/sd/hub.json` names a hub.
4. It reads the schema version of a workflow database that is already there.
   One behind or ahead of the checkout ends the run with what to do: the installer never migrates one.
5. On a new install, it starts with the core pages and turns every built-in part off, such as Messages.
   New means no workflow database and no machine config yet, so a machine rebuilt from its old config keeps its parts. Nothing is removed:
   [Settings, Plugins](plugins.md#built-in-plugins) turns each part on.
6. It runs the `--user` install. This renders the skills and links the commands into `~/.local/bin`.
7. It creates the workflow database at `~/.local/share/sd/sd.db`.
   With a path, it runs `--repo` for that repository, which also creates the database.
8. It writes `~/.config/sd/dashboard.json` as `{"port": 8767}`, unless the file exists.

A second run keeps the database, the config file and the parts you turned on, and names where each file is.
The install line does too: it finds its clone and runs `--solo` again.
It changes nothing when another folder already serves `sd`, or when `~/sd-workflow` is something else.
A database file with no schema, as a run that stopped early leaves, is made whole, with or without a path.
Without a path it also gets the first tasks.

## What it prints

After the install lines, it ends on what to run next:

```text
This machine stands alone: no hub, no satellite, nothing on a schedule.
  Put the commands on PATH: export PATH="<link directory>:$PATH"
  Start the dashboard: <checkout>/dashboard/dashboard.sh serve, then open http://127.0.0.1:8767
  Look at it with sample data first: <checkout>/dashboard/dashboard.sh serve --sample
  File a first task: sd task add "Try sd" --priority 3
  Set a repo up: python3 <checkout>/bin/sd_install.py --repo PATH --reviewers codex
  Reviewers found on PATH, sign-in not checked: codex, claude.
  Later: python3 <checkout>/bin/sd_install.py --jobs on runs builds and merges unattended; sd db backup copies the database, which nothing backs up until then.
```

Some lines show only when they apply:

- The `PATH` line shows when the link directory is not on `PATH`. The installer never edits `PATH`.
- The "Set a repo up" line shows when you named no repository.
  `--reviewers` names the first reviewer found; leave it out to be asked. Nothing is allowed until you run the line.
  A machine-wide `sd.external_reviews` already answers for each repository, so the line then has no `--reviewers`.
- The "Reviewers found" line lists each reviewer of the automatic order whose command is on `PATH`.
  You can still name an enabled reviewer outside that order with `--reviewers`.
- The dashboard line names the port in `dashboard.json`. For a port other than 8767 it reads `serve --port <port>`.
- A "Not found" line shows for `gh` when it is missing, and for the first reviewer when no reviewer is found.

Add the `export` line to your shell profile to keep the commands on `PATH`.
If a step stops with a message, look it up in [Troubleshooting](troubleshooting.md).

## Start the dashboard

```bash
"$HOME/sd-workflow/dashboard/dashboard.sh" serve
```

Then open `http://127.0.0.1:8767`.
The server runs in that terminal until you stop it. It listens on loopback only.
The pack has no `.venv` after `--solo`, so `serve` uses the `python3` on `PATH`.
The dashboard needs the standard library only.

## The first task

```bash
sd task add "Try sd" --priority 3
sd today
```

Open Tasks in the dashboard: the task is there. Work on it from either side:

```bash
sd task status 1 in_progress
sd task note 1 "Read the quick start"
sd task status 1 done
```

Use your task's number in place of `1`.
The [dashboard tour](dashboard-tour.md) says what each page is for.

## Use one piece alone

Each piece runs from a clone with no install: `cd ~/sd-workflow`, then `bin/sd-check -C ~/code/my-repo`.
A test runs each row in a home that `sd` never set up.

| Piece | Needs | Does not need |
|---|---|---|
| `sd-check` | A check command | The install; The database; `gh`; A scheduled job |
| `sd-review` | Your consent; A reviewer CLI | The install; The database; `gh`; A scheduled job |
| `sd-ship`, with the lane | What `sd-review` needs; The database; `gh`; Branch protection | The install; A scheduled job |

- A check command is a `check` target in the repository's Makefile, or a `check:` line in its `CLAUDE.local.md`.
- Your consent is a `reviewers` line in the repository's `CLAUDE.local.md`.
  `python3 bin/sd_install.py --repo ~/code/my-repo --reviewers codex` writes it, and makes the database too. The review does not read that database.
- The database is `sd db init`. Branch protection is on the default branch of a github.com `origin` that you administer.

## What is not set up

Run a later step that names a file in `~/sd-workflow`.

| Not set up | What that means | The later step |
|---|---|---|
| Scheduled jobs | No build and no merge runs unattended | `python3 bin/sd_install.py --jobs on` |
| Backups | Nothing copies the workflow database | `sd db backup`, by hand or from your own scheduled job |
| A repository | No repository is registered, unless you named one | `python3 bin/sd_install.py --repo ~/code/my-repo` |
| `gh` | Without it, `sd-ship` cannot open or merge a pull request | Install `gh`, then run `gh auth login` |
| A reviewer | Without one, `sd-review` has nobody to send a diff to | Install a reviewer CLI, such as `codex` |
| A dashboard service | The dashboard stops with its terminal | `dashboard/dashboard.sh preflight`, then `install` |
| A second machine | No hub connection and no satellite | [Machines](machines.md) |

`--jobs on` loads two launchd jobs on macOS; `--jobs off` removes them.
It does not schedule a backup. [Machines](machines.md) says what the two jobs do.

`preflight` and `install` do not fall back to the `python3` on `PATH`, as `serve` does.
Run the pack's `make setup` first, or set `SD_DASHBOARD_PYTHON` to an interpreter.
`install` only previews until you pass `--apply` with the fingerprint that `preflight` printed.
The dashboard's
[runtime page](https://github.com/platypeeps/sd-workflow/blob/main/dashboard/RUNTIME.md) has the full steps.
