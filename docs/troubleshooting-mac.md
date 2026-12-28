---
title: Troubleshooting a Mac
nav_order: 12
---

# Troubleshooting a Mac

These problems come from macOS, Homebrew or launchd, and they stop `sd` jobs and services.
The [index by symptom](troubleshooting.md#index-by-symptom) lists them beside all the others.
[Unattended Mac](unattended-mac.md) says how to set a Mac up so that most of them never happen.

## Permissions and the firewall

### A job cannot read a folder

- **You see.** `Operation not permitted` in a job's log, or a job that hangs on Documents, Desktop, a network share or an external drive. The same command works in a terminal.
- **Why.** macOS asks for permission before a program reads those places. A launchd job has no window for the question, so the read fails or waits.
- **Fix.** Move the files to a folder that macOS does not protect, such as `~/code`. If the job needs that folder, follow the steps in [macOS privacy permissions](unattended-mac.md#macos-privacy-permissions).
- **Check.** Start the job with `launchctl kickstart -k gui/$(id -u)/LABEL` and read its log. A test in a terminal proves nothing here.

### A privacy grant is gone after an upgrade

- **You see.** A job that could read a folder gets `Operation not permitted`, or hangs, after `brew upgrade`. System Settings can still show the program as allowed.
- **Why.** The grant belongs to one program file. Homebrew installs a new file at a new path. Two Homebrew Python versions share one row in the list, so a grant to one can take it from the other.
- **Fix.** Open **System Settings > Privacy & Security**, find the row, remove the program and add the new file. Better, move the files so that the job needs no grant.
- **Check.** Start the job through launchd and read its log. For the dashboard, `dashboard/dashboard.sh grants` names the Python that cannot read.

### An upgraded tool waits for a click

- **You see.** After an upgrade of `claude` or `codex`, every job that uses it runs into its time limit. The Mac's screen is locked.
- **Why.** macOS marks a new download and asks on the screen before its first start. Each job waits for that one answer.
- **Fix.** Unlock the Mac and answer the question. After each later upgrade, start the tool once by hand: `claude --version`, `codex --version`.
- **Check.** The version prints at once, and the next job ends in its usual time.

### The firewall blocks an upgraded program

- **You see.** After a Homebrew upgrade of Python or `mosh`, other machines cannot connect. A satellite reads `the peer closed the session` or a timeout, or `mosh` hangs while `ssh` works.
- **Why.** The macOS firewall allows one program file. The upgrade installed a new one, and the firewall blocks it.
- **Fix.** Open **System Settings > Network > Firewall > Options** and allow the new program. Or use a terminal, with the full path of the program.
  For Homebrew's Python that is the `Python.app` folder inside the version's folder:

  ```bash
  sudo /usr/libexec/ApplicationFirewall/socketfilterfw --add PROGRAM
  sudo /usr/libexec/ApplicationFirewall/socketfilterfw --unblockapp PROGRAM
  ```

  If this prints `Firewall settings cannot be modified from command line on managed Mac computers`, a company profile holds the setting. Ask the people who manage the Mac.
- **Check.** `socketfilterfw --listapps` shows the new path as allowed, and the other machine connects.

## Scheduled jobs and sleep

### A job does not find a command

- **You see.** `command not found` or `required command not found` in a job's log. The command works in your terminal.
- **Why.** launchd does not read your shell profile, so its `PATH` is short. Homebrew also leaves some tools, such as `rustup`, off every `PATH`.
- **Fix.** Set `PATH` at the top of the script; [Shell](unattended-mac.md#shell) has the line. For `rustup`, add `/opt/homebrew/opt/rustup/bin`. For the dashboard, run its `install` again from a shell that finds the command.
- **Check.** The bare-environment test in [Shell](unattended-mac.md#shell) prints a path for each tool.

### A job stops while it reads the shell file

- **You see.** A script ends with exit code 1 and says nothing. It loads `~/.config/shell/env.sh` near its top.
- **Why.** The script uses `set -e` or `set -u`. One line in the file that fails, or reads an unset variable, ends the script.
- **Fix.** Find the line with `bash -c 'set -eu; . ~/.config/shell/env.sh'`. Write `${NAME:-}` for a variable that can be unset, and add `|| true` to a command that can fail.
- **Check.** The same line prints no error, and `echo $?` prints 0.

### A job does not load

- **You see.** `launchctl bootstrap` exits 5, or `--jobs on` prints `launchd did not load ...`.
- **Why.** launchd is still stopping the old job when the new one arrives. A wrong path or a broken plist gives the same code.
- **Fix.** Wait a few seconds and run it again. If it fails again, run `plutil -lint` on the plist and check that the script it names exists. After you move the pack's folder, run its install step again, because the old path is in the plist.
- **Check.** `launchctl print gui/$(id -u)/LABEL` shows the job.

### A job missed its time

- **You see.** A night job did not run, or it ran in the morning.
- **Why.** A Mac that sleeps runs no job. launchd starts a missed job with a set time after the Mac wakes.
- **Fix.** Let the Mac wake before the job, as [Sleep and missed runs](unattended-mac.md#sleep-and-missed-runs) describes, and keep it on power.
- **Check.** `pmset -g sched` lists the wake, and the job's log has a line at the planned time.

### Git cannot log in from a job

- **You see.** `Permission denied (publickey)` or `terminal prompts disabled` in a job's log, often after a restart.
- **Why.** After a restart, the SSH agent holds no key. A job cannot type the passphrase.
- **Fix.** Store the passphrase in the keychain once, in a terminal: `ssh-add --apple-use-keychain ~/.ssh/id_ed25519`. In the job, run `ssh-add --apple-load-keychain` before Git. Or use HTTPS with your GitHub login: `gh auth setup-git`.
- **Check.** After a restart, start the job and read its log. `ssh -T git@github.com` greets you by name.

## Homebrew and Python

### A service breaks after a Python upgrade

- **You see.** `ModuleNotFoundError: No module named 'zoneinfo'`, or another standard module, in a dashboard or hub that ran well before.
- **Why.** Homebrew deleted the Python that the service still runs on. The next part that it loads is gone.
- **Fix.** Restart each service that runs Python: the dashboard, and `sd db serve` on a hub. For the dashboard, see [The dashboard runs old code](troubleshooting.md#the-dashboard-runs-old-code).
- **Check.** The page or command that failed works. On a hub, also check [the firewall](#the-firewall-blocks-an-upgraded-program).

### Homebrew cannot clean up Tailscale

- **You see.** `Permission denied @ apply2files - /opt/homebrew/Cellar/tailscale/...` from `brew cleanup`.
- **Why.** `sudo brew services` gives the files of that version to root, so your user cannot delete them later.
- **Fix.** Remove the old version's folder that the message names, never the current one: `sudo rm -r /opt/homebrew/Cellar/tailscale/OLD_VERSION`. `brew list --versions tailscale` shows both.
- **Check.** `brew cleanup` ends without an error, and `tailscale status` still answers.

### The tailscale command crashes

- **You see.** `Fatal error: The current bundleIdentifier is unknown to the registry`.
- **Why.** The Tailscale app puts no command on your `PATH`, and it crashes when a link starts it.
- **Fix.** Delete the link. Save these two lines as `~/.local/bin/tailscale`, then run `chmod +x ~/.local/bin/tailscale`:

  ```sh
  #!/bin/sh
  exec /Applications/Tailscale.app/Contents/MacOS/Tailscale "$@"
  ```

- **Check.** `tailscale status` lists your machines.

### Cargo uses the wrong Rust

- **You see.** Cargo ignores `rust-toolchain.toml`, or a gate fails with a Rust version that the repository does not name.
- **Why.** Homebrew's `rust` is on `PATH` before `rustup`. Only `rustup` reads that file.
- **Fix.** Run `brew uninstall rust`, or put `rustup`'s folder first on `PATH`.
- **Check.** `rustup which cargo` and `cargo --version` in the repository name the version from the file.
