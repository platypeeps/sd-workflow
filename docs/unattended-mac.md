---
title: Unattended Mac
nav_order: 9
---

# Unattended Mac

This page sets up a Mac so coding agents and scheduled jobs run while nobody watches.
It covers the shell, agent permissions, launchd jobs, sleep, macOS privacy grants, terminal sessions and security.
Each step ends with a check.

**The main risk: an agent that runs as you can do what you can do.**
It can read your files, use your logins and push with your keys.
The steps below make a mistake less likely and less costly. They do not remove that risk.

Replace `example-repo`, `YOU` and the label `local.example.nightly-review` with your own values.
The commands use Claude Code and Codex; vendor links are in [Reference](#reference).

## Start small

Nobody is there to answer a prompt, enter a password or notice a hang.
Take the next step only after the previous one has worked for a week.

1. Pick one repository with no secrets, no customer data and no deploy rights.
2. Run a read-only agent by hand.
3. Schedule the same read-only run.
4. Let the agent write, in its own worktree, on a branch you review.
5. Let it push branches. Keep merge and deploy for a person or a checked gate.

A read-only run with Claude Code, then with Codex, started from the repository:

```bash
claude -p "List the three riskiest files in this repository." \
  --restricted --tools "Read,Grep,Glob" --strict-mcp-config --max-turns 20 </dev/null
codex exec --sandbox read-only "List the three riskiest files in this repository." </dev/null
```

`--restricted` keeps file tools inside the working directory and skips the repository's own settings.
Without it, `claude -p` runs a repository's hooks and starts its MCP servers, even in a folder you never trusted.

**Check:** `git status --short` prints the same lines before and after the run.

## Shell

A job that works in your terminal can fail under launchd, because launchd does not read your shell profile.

- **PATH is short.** It usually lacks Homebrew and `~/.local/bin`. Set `PATH` at the top of each script.
- **Profiles do not load.** A non-interactive bash reads neither `~/.bashrc` nor `~/.bash_profile`. Put what the job needs in the script.
- **The system bash is 3.2.** It has no associative arrays and no `mapfile`. Write `#!/bin/sh`, or name a newer bash by its full path.
- **Nothing can answer a prompt.** Close stdin with `</dev/null`, or a tool that reads it can wait forever.
- **Open files are limited.** `launchctl limit maxfiles` shows the soft limit, often 256. Raise it in the script with `ulimit -n 4096` if a build needs more.

Test a tool list in a bare environment before you schedule it:

```bash
env -i HOME="$HOME" PATH=/usr/bin:/bin:/usr/sbin:/sbin \
  /bin/bash --noprofile --norc -c 'command -v git timeout lockf claude codex'
```

A tool that prints no path needs a `PATH` entry in your script.
Recent macOS includes `timeout`; if yours does not, Homebrew's `coreutils` has it.

### A job script

Save this as `~/bin/nightly-review.sh`. Keep the real one in a Git repository that the agent cannot write to.

```sh
#!/bin/sh
set -eu
umask 077
PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export PATH
export GIT_TERMINAL_PROMPT=0                  # git fails instead of asking
export GIT_SSH_COMMAND="ssh -o BatchMode=yes" # ssh fails instead of asking

state="$HOME/.local/state/nightly-review"
mkdir -p "$state"

finish() {
  rc=$?
  if [ "$rc" -eq 0 ]; then
    echo "$(date) done"
  else
    echo "$(date) FAILED rc=$rc"
    osascript -e 'display notification "nightly-review failed" with title "Jobs"' || true
  fi
}
trap finish EXIT

cd "$HOME/code/example-repo"
echo "$(date) start: pull"
timeout -k 10 120 git pull --quiet --ff-only
echo "$(date) start: review"
timeout -k 10 900 claude -p "Read README.md and docs/. List statements the code \
contradicts, with file and line. Only if you read every file, make the last \
line RESULT: ok. Otherwise make it RESULT: incomplete." \
  --restricted --tools "Read,Grep,Glob" --strict-mcp-config --max-turns 30 \
  </dev/null >"$state/last.txt"
[ "$(tail -n 1 "$state/last.txt")" = "RESULT: ok" ]
```

- **Bound every slow step.** `timeout -k 10 900` stops the command after 900 seconds and kills it 10 seconds later if it ignores that. Exit code 124 means a timeout. Give `curl` a `--max-time`.
- **Log before each step.** After a hang, the last line names the step.
- **Ask for a result line, and require it to be last.** An agent can exit 0 after it failed at the task. The line is only the agent's own claim, so check the work itself with a test or a diff.
- **Watch the agent's sign-in.** It can expire. `claude auth status --text` shows when it ends.
- **Write long output to a file.** Show an agent only the last lines, for example `tail -n 40`. For a slow command, raise the agent's own limit; Claude Code reads `BASH_DEFAULT_TIMEOUT_MS`.

**Check:** `sh -n ~/bin/nightly-review.sh` prints nothing, then `sh ~/bin/nightly-review.sh` ends with `done`.

## Agent permissions

### Choose a mode

| Mode | What happens without you | Use it for |
| --- | --- | --- |
| `dontAsk` with allow rules | Anything that would prompt is denied | Scheduled jobs |
| `auto` | A classifier reviews actions; its vendor says it "does not guarantee safety" | Sessions you check on |
| `bypassPermissions`, `--yolo` | Checks are off | A disposable container or VM, never your main account |

Codex limits writes to the workspace and turns network access off by default.
Keep that sandbox on, and use `--ask-for-approval never` only together with it.

### Write narrow rules

1. Add rules to `~/.claude/settings.json`. Merge them with what is there:

   ```json
   {
     "permissions": {
       "disableBypassPermissionsMode": "disable",
       "allow": ["Bash(npm test)", "Bash(git add *)", "Bash(git commit *)"],
       "deny": [
         "Read(~/.ssh/**)", "Read(~/.aws/**)", "Read(~/.config/gh/**)", "Read(//**/.env)",
         "Bash(sudo *)", "Bash(security *)", "Bash(gh auth *)", "Bash(git push *)"
       ]
     },
     "sandbox": {
       "enabled": true,
       "failIfUnavailable": true,
       "allowUnsandboxedCommands": false
     }
   }
   ```

2. Allow one command form, not a program that starts other programs. `Bash(npx *)`, `Bash(python3 *)` or `Bash(docker exec *)` allows anything.
3. Treat `Bash(npm test)` as permission to run any code in the repository. The agent can edit the tests.
4. Tell the agent to run one program per line. Each part of `cd dir && tool` needs its own rule; a tool's own directory option, such as `-C dir`, avoids the chain but needs a rule that matches it.
5. If a hook rewrites commands, have the agent write the final form itself. In our runs, auto mode gave no verdict on a rewritten line and the call was denied.

**Check:** run `/permissions` in Claude Code and read the list. Then ask it to run `touch ~/sandbox-probe`: the sandbox answers `Operation not permitted`.

A deny rule matches text. `Bash(git push *)` does not stop `git -C . push` or a script that pushes.
A `Read` deny rule does not stop a script that opens the file.
The sandbox is stronger, because macOS enforces it on the command and its children.
It still does not cover hooks, MCP servers or the agent's own file tools, and it leaves much of your home folder readable.
Use a container or VM for code you do not trust.

`--restricted` runs do not load your user settings. Pass the rules they need with `--settings <file>`.

### Add a hook as a guard

A `PreToolUse` hook can refuse a call that a rule cannot describe, such as a write to a protected checkout.
Exit code 2 blocks the call. Other failures and timeouts let it through unless the hook sets `"onFailure": "block"`.
A hook that reads command text can be bypassed like a rule: use it against mistakes, and the sandbox against bad code.

**Check:** ask the agent for the forbidden action on a test file, and see the refusal.

### Give each writer a worktree

Two agents in one checkout overwrite each other's work. Give each one a worktree and a branch:

```bash
git worktree add ../example-repo-fix -b fix-example
```

A worktree separates files. It does not limit access: the agent can still reach your other folders.
`git worktree remove` also deletes ignored files such as a local `.env`, so save those first.

**Check:** `git worktree list` shows one line per writer.
Limit how many agents build at once. On an overloaded Mac, tests hit their timeouts and look broken.

## Jobs

Use a launchd agent. It runs as you, while you are logged in.
If you run `sd`, `sd_install.py --jobs on` installs its own two jobs; see [Machines](machines.md#what---jobs-on-adds).

1. Save this as `~/Library/LaunchAgents/local.example.nightly-review.plist`. launchd does not expand `~` or `$HOME` here, so write full paths:

   ```xml
   <?xml version="1.0" encoding="UTF-8"?>
   <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
   <plist version="1.0">
   <dict>
     <key>Label</key><string>local.example.nightly-review</string>
     <key>ProgramArguments</key>
     <array>
       <string>/usr/bin/lockf</string>
       <string>-k</string><string>-t</string><string>0</string>
       <string>/Users/YOU/.local/state/nightly-review.lock</string>
       <string>/bin/sh</string>
       <string>/Users/YOU/bin/nightly-review.sh</string>
     </array>
     <key>StartCalendarInterval</key>
     <dict><key>Hour</key><integer>6</integer><key>Minute</key><integer>30</integer></dict>
     <key>StandardOutPath</key><string>/Users/YOU/.local/state/nightly-review.log</string>
     <key>StandardErrorPath</key><string>/Users/YOU/.local/state/nightly-review.log</string>
   </dict>
   </plist>
   ```

   `lockf` skips a run while another one holds the lock, and exits 75.

2. Check the file, load it, and run it now under launchd:

   ```bash
   mkdir -p ~/.local/state
   plutil -lint ~/Library/LaunchAgents/local.example.nightly-review.plist
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.example.nightly-review.plist
   launchctl kickstart gui/$(id -u)/local.example.nightly-review
   ```

3. **Check:** when it ends, read the log and the exit code:

   ```bash
   tail -n 5 ~/.local/state/nightly-review.log
   launchctl print gui/$(id -u)/local.example.nightly-review | grep 'last exit code'
   ```

A run from your terminal does not test the job: it has your PATH, your environment and your terminal's privacy grants.
After you move a script or edit the plist, run `launchctl bootout gui/$(id -u)/local.example.nightly-review`, wait a few seconds, then bootstrap again. `bootout` also stops a running job.

If a job is much slower than the same command in a terminal, look at `ProcessType`.
launchd limits CPU and disk use when the key is absent. `Interactive` lifts those limits, so use it only for real work.

### Sleep and missed runs

- **Asleep at the set time:** a `StartCalendarInterval` job runs once at the next wake, however many times it was missed.
- **`StartInterval`:** a time that passes during sleep is skipped.
- **Powered off:** the run waits for the next set time.

Pick a time when the Mac is awake, or schedule a wake a few minutes before the job.
The second command needs admin rights and **replaces** any repeating power schedule you have, so read the first one's output:

```bash
pmset -g sched
sudo pmset repeat wakeorpoweron MTWRFSU 06:25:00
```

**Check:** `pmset -g sched` lists the event under `Repeating power events`.
Undo it with `sudo pmset repeat cancel`, which cancels every repeating event.

A sleeping laptop can also wake briefly for maintenance with little network. A job in that window can fail on its first network call.
To keep the Mac awake for one command only, put `caffeinate -i` before it.

### Hear about failures

The script above shows a notification, which helps only if you are at the screen. Send it to a channel you read, without log lines, which can hold secrets.
A job that never starts sends nothing. Have a second job compare the last `done` line with the schedule, and report a job that is late.

**Check:** add `exit 1` after the `trap` line, kickstart the job, and see the notice arrive. Then remove it.

## macOS privacy permissions

macOS asks for consent before a program reads places such as Desktop, Documents, Downloads, iCloud Drive and network volumes.
A launchd job has no one to click. In our tests an ungranted read sometimes failed and sometimes hung.

1. **Avoid the grant.** Keep repositories, state and logs outside those folders, for example in `~/code` and `~/.local/state`.
2. **If a job needs one folder,** grant that folder to one small, dedicated program, not the whole disk.
3. **Do not give Full Disk Access to a shell, `python3`, `node` or your terminal** to fix a job. Apple says Full Disk Access lets an app read, change, delete and export data without asking. For a shell or interpreter, that means every script it runs.
4. **Test under launchd.** A terminal with a grant passes it to what you run there, so the test passes and the job fails.

We observed the following; Apple does not document all of it, and it can change between releases:

- The grant belongs to the program that does the read, or to the program that started it, not to your script.
- A grant can stop working after an upgrade or rebuild, because the program's path or signature changed. Homebrew's versioned paths make this common.
- A grant to an Apple tool such as `/usr/bin/python3` did not always apply under launchd.

If a job stops working, look up its message in [Troubleshooting](troubleshooting.md#index-by-symptom).

**Check:** after each macOS, Homebrew or agent update, kickstart the job and read its log.
Review **System Settings > Privacy & Security** and remove entries you no longer need.

## herdr and other multiplexers

A terminal multiplexer keeps an agent's session alive when you close the window or lose the connection.
[herdr](https://herdr.dev) is built for coding agents; `tmux` does the same basic job.
Use one for sessions you return to, and launchd for scheduled work.

```bash
herdr --session example   # start or attach; detach leaves it running
herdr session list
herdr integration status  # which agents can resume after a restart
```

**Check:** start a session, close the terminal window, and attach again. The process still runs.

- **A server restart ends the processes.** herdr restores the layout and can resume supported agents, but not a build in progress.
- **Any process that runs as you may be able to control it.** herdr's local socket lets a client read panes, send keys and start agents. Its documentation describes no login for that socket. Do not keep a root shell or a production session beside an agent.
- **A pane keeps what it printed.** Tokens, prompts and customer data stay in its history. herdr does not save pane history to disk by default for this reason; leave that off.
- **Remote attach uses SSH.** Whoever can log in as you can attach.

## Security

### Prompt injection

An agent reads text that other people wrote: issues, pull requests, web pages, dependencies and logs.
Any of it can contain instructions, and no filter catches them all.

- Do not combine three things in one run: untrusted text, secrets, and a way to send data out.
- Let a run that reads public issues write only a report. A person or a second, checked step acts on it.
- Limit network access. With Claude Code's sandbox, set `sandbox.network.allowedDomains` and `strictAllowlist`. A broad host such as `github.com` still lets data out.
- Do not start an unattended run in a repository you have not read. Its hooks, MCP servers, build scripts and tests are code.

### Blast radius

A separate macOS account for agents keeps them out of your home folder, Keychain and browser logins.
A VM or container separates more. Use one of them once agents push code or read untrusted text every day.
A launchd agent runs only while its account is logged in, so the second account must stay logged in too.
Keep a backup that the agent's account cannot delete, and protect the main branch on the server.

### Secrets

- Never put a secret in a command's arguments, a plist (`EnvironmentVariables` included), a log, a prompt or a tracked file. Other processes can read arguments, and transcripts keep prompts and output.
- Do not let an agent print environments or full process lists (`env`, `ps e`). Use `pgrep -x NAME` to test for a process.
- Store a token in the Keychain. Run `security add-generic-password -a "$USER" -s example-job-token -w`. With `-w` last it asks for the value, so the value stays out of your shell history.
  A script reads it with `security find-generic-password -s example-job-token -w`, which prints the value: capture it, never log it. Do not add `-A`, which lets any application read the item without a warning.
- A password manager's service account works too. Limit it to one vault that holds only what the jobs need.
- Any process that runs as you may read what your job reads. Storage protects a token at rest; a narrow token limits the damage.
- Use one token per job. For GitHub, use a fine-grained token with selected repositories, the fewest permissions and an expiry date.

**Check:** search your job logs for the first characters of a token's type, such as `github_pat_`, and find none.

### sudo

Do not give an agent your password or a general `NOPASSWD: ALL` rule. **That makes the agent root.**
If a job needs one privileged action, allow one script with no arguments:

```text
YOU ALL=(root) NOPASSWD: /Library/ExampleTools/restart-example ""
```

The script and every folder above it must belong to root, and only root may write to them. Otherwise an agent edits the script and becomes root.
Check the syntax first, because a broken sudoers file can lock you out of `sudo`:

```bash
sudo visudo -cf ./example-sudoers && \
  sudo install -m 440 -o root -g wheel ./example-sudoers /etc/sudoers.d/example
```

**Check:** `sudo -k`, then `sudo -n true` fails while `sudo -n /Library/ExampleTools/restart-example` works. In the job, use `sudo -n` too: it fails instead of asking.

### FileVault, login and a Mac that stays awake

Keep FileVault on. macOS then does not offer automatic login, so after a restart your jobs wait until someone logs in.
Do not turn FileVault off to avoid that: **anyone who takes the Mac could then read the disk.**
From macOS 26, if Remote Login is on, you can unlock the disk after a restart over SSH with your password; see `man apple_ssh_and_filevault`.
`sudo fdesetup authrestart` restarts once without the unlock screen. Apple's manual says FileVault protection is reduced during that restart.

A Mac that stays awake and logged in holds unlocked keys. Lock the screen, require a password at once, and keep the Mac in a locked room.
Locking the screen does not stop launchd agents or terminal sessions.

### Remote access and local services

- Turn on Remote Login only if you need it. Choose "Only these users", and leave "Allow full disk access for remote users" off.
- Reach the Mac through a private network or VPN. Do not forward SSH or Screen Sharing from your router.
- Use SSH keys, and do not forward your agent (`ssh -A`) to a machine you do not control.
- Bind dashboards and development servers to `127.0.0.1`. Local programs, agents included, can still reach them, so a service that changes things needs a login.

**Check:** `lsof -nP -iTCP -sTCP:LISTEN` lists your listening programs. An address that starts with `*` accepts connections from the network, subject to the firewall.

### Updates and supply chain

Updates fix security holes, and they also change the programs your jobs trust.

- Avoid `curl | bash` in anything unattended. Homebrew trusts only its official taps by default. Read a third-party tap before you trust it.
- Claude Code's native install updates itself. Its `stable` channel runs about a week behind; Homebrew's `claude-code` cask updates only when you upgrade it.
- Commit lockfiles, and review each change to one. Treat a plugin, skill or MCP server as a program that runs as you.
- Update while you are there, then run each job once.

### Stop everything

Write this down with your own labels, and rehearse it once. It ends running work, so unsaved changes can be lost.

1. Disconnect the network if data may be leaving.
2. Stop the jobs. `disable` keeps them off after a restart:

   ```bash
   launchctl disable gui/$(id -u)/local.example.nightly-review
   launchctl bootout gui/$(id -u)/local.example.nightly-review
   ```

   For `sd`, run `python3 bin/sd_install.py --jobs off` from the checkout.
3. Stop the sessions: `herdr session stop example`, then `herdr server stop`.
4. Stop agents that remain: `pkill -x claude` and `pkill -x codex`.
5. From another device, revoke the tokens and SSH keys the agent could read. Deleting them from the Mac does not revoke them.
6. Keep the logs and transcripts, and review recent pushes, new LaunchAgents and new SSH keys.

**Check:** `pgrep -x claude` and `pgrep -x codex` print nothing, and `launchctl print` no longer finds your label.
`launchctl enable` with the same target undoes the `disable`.

### Review checklist

Go through this each month and after each new job.

- [ ] Each job has a time limit, a lock and a failure notice, and ran under launchd since the last update.
- [ ] Allow rules name single commands, and bypass mode is off.
- [ ] No job combines untrusted text, secrets and open network access.
- [ ] Tokens are narrow and have an expiry date.
- [ ] `~/Library/LaunchAgents` and `/etc/sudoers.d` hold only files you know.
- [ ] No shell or interpreter has Full Disk Access, and `fdesetup status` says FileVault is on.
- [ ] No unexpected program listens on the network.
- [ ] You can restore from backup, and you have rehearsed the stop steps.

### What remains

With all of this in place, an agent in your account can still read most of your files and act through your open logins.
A malicious instruction can still succeed, and rules, classifiers and sandboxes have gaps.
If you cannot accept the loss of something this account can reach, move it to another account or another machine.

## Reference

- Claude Code: [permissions](https://code.claude.com/docs/en/permissions), [permission modes](https://code.claude.com/docs/en/permission-modes), [non-interactive runs](https://code.claude.com/docs/en/headless), [hooks](https://code.claude.com/docs/en/hooks), [sandboxing](https://code.claude.com/docs/en/sandboxing), [isolated environments](https://code.claude.com/docs/en/sandbox-environments), [worktrees](https://code.claude.com/docs/en/worktrees), [security](https://code.claude.com/docs/en/security), [setup and updates](https://code.claude.com/docs/en/setup)
- Codex: [approvals and security](https://learn.chatgpt.com/docs/agent-approvals-security), [non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode)
- herdr: [session state](https://herdr.dev/tui/docs/session-state/), [socket API](https://herdr.dev/tui/docs/socket-api/), [connecting machines](https://herdr.dev/tui/docs/connecting-machines/)
- Apple: [scheduled jobs](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/ScheduledJobs.html), [Full Disk Access](https://support.apple.com/149699), [access to files](https://support.apple.com/guide/security/secddd1d86a6/web), [automatic login](https://support.apple.com/102316), [Remote Login](https://support.apple.com/guide/mac-help/mchlp1066/mac)
- Manual pages on your Mac: `launchd.plist`, `launchctl`, `lockf`, `timeout`, `pmset`, `caffeinate`, `security`, `sudoers`, `fdesetup`
- [GitHub personal access tokens](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens), [1Password service accounts](https://www.1password.dev/service-accounts/), [Homebrew security](https://docs.brew.sh/Homebrew-Security-and-Supply-Chain)
- In `sd`: [builder sandbox](configuration.md#builder-sandbox), [security settings](configuration.md#security), [machines and jobs](machines.md)
