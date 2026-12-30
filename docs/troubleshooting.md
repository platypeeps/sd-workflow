---
title: Troubleshooting
nav_order: 10
---

# Troubleshooting

Find what you see in the index, then open its entry.
Each entry says why it happens, how to fix it and how to check the fix.
`...` stands for a part that differs on your machine, such as a path or a name.

First, try these three in the pack's folder. They only read:

```bash
python3 bin/sd_install.py --status   # what is installed, and what differs
sd today                             # what needs you
dashboard/dashboard.sh health --config ~/.config/sd/dashboard.json
```

Run each command that starts with `python3 bin/` or `dashboard/` in the pack's folder.
That is `~/sd-workflow` when the install line made it; use your own folder if it is elsewhere.

## Index by symptom

**Install and commands**

- `sd needs Git` or `sd needs Python 3.14 or newer`: [The install line stops at once](#the-install-line-stops-at-once)
- `is already installed from` or `exists and is no clone of sd`: [The install line changes nothing](#the-install-line-changes-nothing)
- `sd: command not found`, `is not on PATH in this shell`: [The shell does not find sd](#the-shell-does-not-find-sd)
- `exists and is not a link to`: [A file is in the way of a command](#a-file-is-in-the-way-of-a-command)
- `--pull refuses`: [The pack does not update](#the-pack-does-not-update)
- `the database is at schema version`: [The database and the pack do not match](#the-database-and-the-pack-do-not-match)
- `is not inside a git checkout`, `still missing`: [A repository is not ready](#a-repository-is-not-ready)
- `refusing-to-borrow`, `No module named`, no `.venv/bin/python`: [A worktree has no Python environment](#a-worktree-has-no-python-environment)

**Dashboard**

- `missing installed runtime`: [The dashboard service finds no Python](#the-dashboard-service-finds-no-python)
- `Address already in use`, `Configured backend port differs from --port`: [The dashboard port is wrong or taken](#the-dashboard-port-is-wrong-or-taken)
- `its session ended`: [A button says the session ended](#a-button-says-the-session-ended)
- `Untrusted dashboard host`: [The dashboard refuses the address](#the-dashboard-refuses-the-address)
- An old page after an update, or `health` exits 1: [The dashboard runs old code](#the-dashboard-runs-old-code)
- `its @secret did not resolve`, `gave no answer within`: [A secret does not resolve](#a-secret-does-not-resolve)

**Plugins**

- A page is missing, `did not import`, `is written for interface`: [A plugin does not load](#a-plugin-does-not-load)
- `is off on this machine, so nothing was written`: [A built-in page is off](#a-built-in-page-is-off)
- `HEAD is detached`, `does not fast-forward`, `uncommitted or untracked files`: [A plugin does not update](#a-plugin-does-not-update)

**Logins and limits**

- `Not logged in`, `OAuth refresh token is no longer valid`: [Claude is not logged in](#claude-is-not-logged-in)
- `gh is installed but not authenticated`, ``Run `codex login` ``: [GitHub or Codex is not logged in](#github-or-codex-is-not-logged-in)
- A tool server connects but lists no tools: [An MCP server has no tools](#an-mcp-server-has-no-tools)
- `hit its usage limit`: [Builds wait for a usage limit](#builds-wait-for-a-usage-limit)

**Reviews, gate and lane**

- `no reviewer resolves`, `consents to nobody`: [No reviewer may read the code](#no-reviewer-may-read-the-code)
- `no gate slot came free`, or a run that seems to hang: [A run waits for a gate slot](#a-run-waits-for-a-gate-slot)
- `is behind the current default branch`: [The branch is behind](#the-branch-is-behind)
- `is not protected`, `does not enforce administrators`: [Merge refuses the branch protection](#merge-refuses-the-branch-protection)
- `no github.com remote named origin`, `is not registered`: [The repository is not known](#the-repository-is-not-known)
- A lane entry reads failed: [A lane entry failed](#a-lane-entry-failed)
- `already runs the dispatcher or the lane`: [The unattended jobs do not turn on](#the-unattended-jobs-do-not-turn-on)
- `sandbox required but unavailable`, `deny network-outbound`: [Builder sandbox](configuration.md#builder-sandbox)

**Hub and satellites**

These entries are on [Troubleshooting a hub and its satellites](troubleshooting-hub.md).

- `the sd hub at ... is unreachable`: [The satellite cannot reach the hub](troubleshooting-hub.md#the-satellite-cannot-reach-the-hub)
- `Tailscale is stopped`, `Tailscale does not name this node`: [Tailscale is down](troubleshooting-hub.md#tailscale-is-down)
- `the peer closed the session`, `refused the peer`: [The hub closes the connection](troubleshooting-hub.md#the-hub-closes-the-connection)
- `sd_db build mismatch`: [Hub and satellite run different builds](troubleshooting-hub.md#hub-and-satellite-run-different-builds)
- `a machine is a hub or a satellite, not both`: [A satellite has its own database](troubleshooting-hub.md#a-satellite-has-its-own-database)
- `runs on the sd hub only`: [A command runs on the hub only](troubleshooting-hub.md#a-command-runs-on-the-hub-only)
- `did not commit`, `the outcome of write transaction`: [A write was cut off](troubleshooting-hub.md#a-write-was-cut-off)
- `sd` works in a terminal but not inside Codex: [The Codex sandbox blocks the hub](troubleshooting-hub.md#the-codex-sandbox-blocks-the-hub)

**The Mac itself**

These entries are on [Troubleshooting a Mac](troubleshooting-mac.md).

- `Operation not permitted`, or a job that hangs on a folder: [A job cannot read a folder](troubleshooting-mac.md#a-job-cannot-read-a-folder)
- A job that worked fails after an upgrade: [A privacy grant is gone after an upgrade](troubleshooting-mac.md#a-privacy-grant-is-gone-after-an-upgrade)
- Every agent job hangs after an upgrade: [An upgraded tool waits for a click](troubleshooting-mac.md#an-upgraded-tool-waits-for-a-click)
- `No module named 'zoneinfo'` in a running service: [A service breaks after a Python upgrade](troubleshooting-mac.md#a-service-breaks-after-a-python-upgrade)
- Other machines cannot connect after an upgrade, `managed Mac computers`: [The firewall blocks an upgraded program](troubleshooting-mac.md#the-firewall-blocks-an-upgraded-program)
- `command not found` in a job only: [A job does not find a command](troubleshooting-mac.md#a-job-does-not-find-a-command)
- A job ends at once and logs nothing: [A job stops while it reads the shell file](troubleshooting-mac.md#a-job-stops-while-it-reads-the-shell-file)
- `launchctl bootstrap` exits 5, `launchd did not load`: [A job does not load](troubleshooting-mac.md#a-job-does-not-load)
- A night job did not run: [A job missed its time](troubleshooting-mac.md#a-job-missed-its-time)
- A job is much slower than in a terminal: [Jobs](unattended-mac.md#jobs)
- `Too many open files` in a job, or `Reading additional input from stdin...` and then nothing: [Shell](unattended-mac.md#shell)
- `Permission denied (publickey)`, `terminal prompts disabled`: [Git cannot log in from a job](troubleshooting-mac.md#git-cannot-log-in-from-a-job)
- `Permission denied @ apply2files`: [Homebrew cannot clean up Tailscale](troubleshooting-mac.md#homebrew-cannot-clean-up-tailscale)
- `The current bundleIdentifier is unknown to the registry`: [The tailscale command crashes](troubleshooting-mac.md#the-tailscale-command-crashes)
- Cargo ignores `rust-toolchain.toml`: [Cargo uses the wrong Rust](troubleshooting-mac.md#cargo-uses-the-wrong-rust)

## Install and commands

### The install line stops at once

- **You see.** `sd needs Git.` or `sd needs Python 3.14 or newer as python3`, from the install line, or later from `sd`, `sd-check`, `sd-review` or `sd-ship`.
- **Why.** The pack needs both, and the Python that comes with macOS is older. Each command starts the first `python3` on `PATH`.
- **Fix.** For Git, run `xcode-select --install`. For Python, run `brew install python`; without Homebrew, install it from [python.org](https://www.python.org/downloads/).
  When the install line finds a newer Python under another name, it prints the `export PATH=…` line that makes it `python3`: run that line, and add it to your shell profile.
  Open a new terminal and run the install line again.
- **Check.** `python3 --version` prints 3.14 or newer, and `git --version` prints a version.

### The install line changes nothing

- **You see.** `sd is already installed from ..., so nothing changed`, or `~/sd-workflow exists and is no clone of sd`.
- **Why.** The install line never replaces another install or a folder that it did not make.
- **Fix.** For the first message, run the update command that it prints. For the second, move `~/sd-workflow` away and run the line again.
- **Check.** `python3 bin/sd_install.py --status` names the folder that serves `sd`.

### The shell does not find sd

- **You see.** `sd: command not found`, or `warning: ... is not on PATH in this shell` from the installer.
- **Why.** The commands are links in `~/.local/bin`. The installer never edits your `PATH`.
- **Fix.** Add `export PATH="$HOME/.local/bin:$PATH"` to `~/.zshrc`, or to your own shell's profile. Open a new terminal.
- **Check.** `command -v sd` prints a path in `~/.local/bin`.

### A file is in the way of a command

- **You see.** `error: ... exists and is not a link to ...; move it or pass --bin-dir`.
- **Why.** Another program or an old copy has the same name. The installer does not overwrite it.
- **Fix.** Move that file away, or choose another folder with `--bin-dir DIR`. Run `python3 bin/sd_install.py --user` again.
- **Check.** `python3 bin/sd_install.py --verify` exits 0.

### The pack does not update

- **You see.** `serving checkout is detached`, `is on ..., not main` or `has uncommitted changes`, each with `--pull refuses`.
- **Why.** `--pull` only moves a clean checkout forward on `main`, so it never loses your changes.
- **Fix.** Commit or move your changes, then `git -C ~/sd-workflow switch main` and pull again.
  On a machine that the `system` repository manages, the checkout is detached on purpose. Use `repo-sync refresh` on the hub or `repo-sync follow` on a satellite, and do not switch it.
- **Check.** `python3 bin/sd_install.py --pull` ends without an error. On a managed machine it always refuses; there, `python3 bin/sd_install.py --status` shows what is installed.

### The database and the pack do not match

- **You see.** `the database is at schema version ... and this library is built for ...`.
- **Why.** One of the two is newer. The pack never migrates a database by itself.
- **Fix.** The message ends with the command for your case.
  - The database is newer: update the pack, as in [The pack does not update](#the-pack-does-not-update).
  - The pack is newer: stop the dashboard and the jobs. Run `sd db backup`, then `sd db migrate`. Start them again.
- **Check.** `sd today` prints its tables.

### A repository is not ready

- **You see.** `... is not inside a git checkout, so nothing was registered`, or a list that starts with `still missing`.
- **Why.** Review and ship need a Git repository, a GitHub remote, a login and a reviewer.
- **Fix.** Run `git init` in a new folder. For the list, do what each `fix:` line says. Then run `python3 bin/sd_install.py --repo PATH` again; a second run is safe.
- **Check.** The run prints no `still missing` list.

### A worktree has no Python environment

- **You see.** `refusing-to-borrow: ...`, `No module named ...`, or `.venv/bin/python: No such file or directory` in a worktree of the pack.
- **Why.** A new Git worktree has no `.venv`. The pack does not use the one of another checkout.
- **Fix.** In the worktree, run `make setup VENV=.venv`.
- **Check.** `.venv/bin/python --version` prints a version there.

## Dashboard

### The dashboard service finds no Python

- **You see.** `dashboard: missing installed runtime ...` from `preflight` or `install`.
- **Why.** The service needs the pack's own environment. Only `serve` can use the `python3` on your `PATH`.
- **Fix.** Run `make setup` in the pack, or set `SD_DASHBOARD_PYTHON` to a Python of 3.14 or newer.
- **Check.** `dashboard/dashboard.sh preflight --config ~/.config/sd/dashboard.json` prints a plan and a fingerprint.

### The dashboard port is wrong or taken

- **You see.** `OSError: [Errno 48] Address already in use`, or `Configured backend port differs from --port.`
- **Why.** Another program, often a second dashboard, holds the port. Or `--port` and the config file name two ports.
- **Fix.** `lsof -nP -iTCP:8767 -sTCP:LISTEN` names the program. Stop it, or put another port in `~/.config/sd/dashboard.json`, such as `{"port": 8790}`. Start with the same number: `dashboard/dashboard.sh serve --port 8790`.
- **Check.** The page opens at `http://127.0.0.1:` and that port.

### A button says the session ended

- **You see.** `its session ended, as it does after an hour or when the dashboard restarts.`
- **Why.** A page holds a session of its own. The server drops it after an hour and at each restart.
- **Fix.** Reload the page. Copy text that you typed first.
- **Check.** The same button works.

### The dashboard refuses the address

- **You see.** `Untrusted dashboard host.` with status 403.
- **Why.** The dashboard answers only to `127.0.0.1`, `localhost` and the private address in its config. This stops other sites from using it.
- **Fix.** On the same machine, open `http://127.0.0.1:8767`. For another device, set up the [private front door](https://github.com/platypeeps/sd-workflow/blob/main/dashboard/RUNTIME-REFERENCE.md#private-front-door) and open the address it names. A tunnel or proxy of your own is refused.
- **Check.** Today opens.

### The dashboard runs old code

- **You see.** A page looks as it did before an update, a new plugin is missing, or `dashboard/dashboard.sh health` exits 1.
- **Why.** The server reads its code and its plugins at the start.
- **Fix.** For `serve` in a terminal, stop it with Ctrl-C and start it again. For the service, press Restart in Settings or run the line that `health` prints:

  ```bash
  launchctl kickstart -k gui/$(id -u)/local.system-tools.sd-dashboard
  ```

- **Check.** `dashboard/dashboard.sh health --config ~/.config/sd/dashboard.json` exits 0.

### A secret does not resolve

- **You see.** `dashboard.sh: unset, its @secret did not resolve: ...`, or `secret ... gave no answer within 10 s`.
- **Why.** The secret store was locked, slow or offline when the dashboard started. Only the parts that need that value stop.
- **Fix.** Wait: the dashboard tries again in the background. When Machines, a built-in plugin, says `no more tries`, unlock the store and restart the dashboard. If it comes back, use a `keychain:` reference for that value.
- **Check.** The warning is gone from Machines. [Security](configuration.md#security) says how tools read secrets.

## Plugins

### A plugin does not load

- **You see.** Its page is missing, or a message such as `a page module did not import`, `did not answer within` or `the plugin is written for interface ...`.
- **Why.** The dashboard reads plugins once, at its start. It skips one that fails and shows the rest.
- **Fix.** Run `sd plugin list`; then fix the cause its view in Settings, under Plugins, names.
  - Not in the list: `sd plugin add PATH`.
  - A newer interface: update the pack, or run `sd plugin update NAME --commit SHA` with an older commit.
  - No answer: the plugin's folder is on a disk that is slow or not connected.

  Then restart the dashboard.
- **Check.** The page is in the sidebar, and its view in Settings names no cause.

### A built-in page is off

- **You see.** Messages, Designs, Notes, Briefs, Skills, Learning, Metrics, Tickets, Decide, Machines, Activity or Jobs is not in the sidebar and its address, such as `/messages`, is not found, or `sd reports messages` says `Messages is off on this machine, so nothing was written`, or `Slack is off` in its place. With Slack off, Messages says `Nothing feeds Messages`. With Briefs off, Today shows no briefs line and Jobs has no Cadence view. With Vault off, Learning is gone, and Notes shows no daily note and no Vault section. With Metrics off, Today's spend line and the Usage list link no Metrics. With Sessions off, no row shows Fix, Skills shows no Run, and Sign in for a login that needs a Claude session answers `the Sessions plugin is off` with the line to run in a terminal. With Tickets off, no area page counts tickets and Settings lists no ticket categories. With Jira off, Tickets, Tracked and Today show no Jira ticket, `sd status` has no Jira section, a task has no File Jira issue, and `sd db repo jira-project` answers `Jira is off on this machine, so nothing was written`. With Decide off, Tasks lists the ideas and followups. With Activity off, the Timeline on Today draws no lane for merges, runs, reviews or commands. With Publishing off, Documents and Briefs show no Publish to, Publish now or Destination, no copy is queued for Drive or Notion, and `sd writing publication-status` and the other publication verbs say `Publishing is off on this machine, so nothing was written`. With Experiments off, a task shows no Experiments field, and `sd task edit N --experiment` refuses the same way. With Jobs off, the scheduled jobs still run and Today still lists their reports, but Fix on a report of an expired login is off, as its Sign in is on Jobs.
- **Why.** The built-in plugin is off on this machine: a new install starts that way, or someone turned it off. Its settings and rows stay.
- **Fix.** In Settings, under Plugins, press **Turn on** beside it under Built in; Learning is in Vault, and Messages needs Slack too. Then restart the dashboard.
- **Check.** `sd plugin list` shows it as built-in, and the page is in the sidebar; for Sessions, Fix is on a task's row; for Jira, `sd shadow sync` names `jira`; for Publishing, Publish to is in a brief's Details; for Experiments, the field is in a task's Details. Run the refused command again: it wrote nothing.

### A plugin does not update

- **You see.** `has uncommitted or untracked files`, `HEAD is detached, so it follows no branch`, or `does not fast-forward to its upstream`.
- **Why.** An update only moves a clean checkout forward on its branch, so it never loses your work.
- **Fix.** In the plugin's folder, commit or remove the files. For a detached one, switch to its branch, or pin it with `sd plugin update NAME --commit SHA`. For one that does not fast-forward, push or drop your own commits.
- **Check.** `sd plugin update NAME` ends without a refusal. A pinned plugin always refuses it; there, the update with `--commit` ended without an error. Restart the dashboard after it.

## Logins and limits

### Claude is not logged in

- **You see.** `Not logged in · Please run /login` or `OAuth refresh token is no longer valid`, often only in a job.
- **Why.** The login ended. Or a launchd job cannot read the login that your terminal uses.
- **Fix.** In a terminal, run `claude` and then `/login`. For jobs, run `claude setup-token` and export the token as `CUSTOM_CLAUDE_CODE_OAUTH_TOKEN` in `~/.config/shell/env.sh`. Keep that file private: `chmod 600`.
- **Check.** `claude auth status --text` shows the login. The next job's log has no login line.

### GitHub or Codex is not logged in

- **You see.** ``gh is installed but not authenticated; run `gh auth login` `` or ``Run `codex login` and try again``.
- **Why.** Shipping uses your `gh` login, and a Codex review uses your `codex` login. Either can end.
- **Fix.** Run `gh auth login` or `codex login` in a terminal, as the same user that runs the jobs.
- **Check.** `gh auth status` and `codex login status` name your account.

### An MCP server has no tools

- **You see.** Claude Code says a server connected, but it lists no tools. Or a tool answers `Google Authentication Needed` or `Please reauthenticate using 'aws login'`.
- **Why.** The server runs, but the login behind it ended.
- **Fix.** Sign in to that service again, for instance with `aws login`. Then start a new session.
- **Check.** `/mcp` in the new session shows the server's tools.

### Builds wait for a usage limit

- **You see.** `the builder's Claude account hit its usage limit; builds on this host hold until ...`.
- **Why.** The plan's limit is spent. Queued builds wait and start by themselves later.
- **Fix.** Wait for that time. To build sooner after you add usage, unset the setting that the message names, with `sd config unset`.
- **Check.** The Queue shows the next build as running. [Cost and usage limits](advice-cost.md) says how to use less.

## Reviews, gate and lane

### No reviewer may read the code

- **You see.** `no reviewer resolves`, `this repository consents to nobody`, or `no provider registry at ...`.
- **Why.** A review sends your diff to another company's model, so you must allow it first.
- **Fix.** Allow a reviewer for one repository: `python3 bin/sd_install.py --repo PATH --reviewers codex`. If the registry is missing, run `python3 bin/sd_install.py --user` first.
- **Check.** `sd-review --dry-run` in that repository names the reviewer and sends nothing. [Providers](providers.md) lists the entries.

### A run waits for a gate slot

- **You see.** A ship or test run prints nothing for a long time, or ends with `no gate slot came free within ...` and exit code 75.
- **Why.** Only a few test runs may use the machine at once. The others wait in order. Exit 75 means that the command did not run; it is not a failed test.
- **Fix.** `sd gate status` shows who holds a slot and who waits. Wait, or run the command again later.
- **Check.** `sd gate status` lists your run as a holder.

### The branch is behind

- **You see.** `the branch is behind the current default branch`, or `the pull request is BEHIND ...`.
- **Why.** Another change landed first, and the branch protection asks for an up-to-date branch.
- **Fix.** Run `sd-ship prepare --catch-up` with the same item. It merges the default branch into yours and never rebases. Solve a conflict by hand, then prepare again.
- **Check.** `sd-ship merge` no longer says that the base moved. [Shipping recovery](https://github.com/platypeeps/sd-workflow/blob/main/skills/sd-ship/references/recovery.md#a-branch-behind-its-base) has the details.

### Merge refuses the branch protection

- **You see.** `branch ... is not protected`, or `branch protection does not enforce administrators`.
- **Why.** `sd-ship` merges only where GitHub itself refuses a merge without the checks, for you too.
- **Fix.** Run `python3 bin/sd_install.py --repo PATH` in a terminal and answer yes to its offer to protect the branch. For a rule that exists, turn on **Do not allow bypassing the above settings** in GitHub under Settings, Branches.
- **Check.** `sd-ship merge` passes that step. [No-CI mode](configuration.md#no-ci-mode) says which rules it reads.

### The repository is not known

- **You see.** `this checkout has no github.com remote named origin`, or `repository ... is not registered`.
- **Why.** `sd` finds a repository by its row in the database and its `origin` remote.
- **Fix.** Add the remote with the command that the message prints. Then run `sd db repo add .` in the checkout.
- **Check.** `sd db repo list` shows the repository.

### A lane entry failed

- **You see.** An entry reads failed in `sd-ship lane list` or in the Queue.
- **Why.** The entry gives its own reason, such as a failed test, a review blocker or a conflict.
- **Fix.** Read the reason first.
  - The branch needs a change: commit it, then run the same `sd-ship lane enqueue` line as before with `--expected-head` set to the new commit, which `git rev-parse HEAD` prints. `retry` refuses a branch that moved.
  - Nothing in the branch needs to change, such as after a network fault: `sd-ship lane retry ITEM`.

  Do not merge by hand on GitHub: that skips the checks and leaves the item open.
- **Check.** `sd-ship lane list` shows the entry as pending, then merged.

### The unattended jobs do not turn on

- **You see.** `... already runs the dispatcher or the lane; each would run twice` from `--jobs on`.
- **Why.** Another launchd job on this machine already starts the builds or the merges.
- **Fix.** Keep one of the two. To use the pack's jobs, unload the one that the message names: `launchctl bootout gui/$(id -u)/LABEL`. Remove its file from `~/Library/LaunchAgents`, then run `--jobs on` again.
- **Check.** `launchctl list | grep sd` shows each job once. Logs are in `~/.local/state/sd/jobs/`.
