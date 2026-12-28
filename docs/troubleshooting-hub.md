---
title: Troubleshooting a hub and its satellites
nav_order: 11
---

# Troubleshooting a hub and its satellites

These problems need two machines. On one machine, `sd` uses no hub and no network.
The [index by symptom](troubleshooting.md#index-by-symptom) lists them beside all the others.
[Machines](machines.md) explains the two roles. The commands `repo-sync` and `machine-setup` come from the `system` repository.

### The satellite cannot reach the hub

- **You see.** `the sd hub at hub.example.test:8769 is unreachable: ...`.
- **Why.** The hub is off or asleep, its listener is down, Tailscale is down, or a firewall is in the way.
- **Fix.** Go in this order:
  1. On the satellite, run `tailscale ping HUB`. No answer: wake the hub, then see [Tailscale is down](#tailscale-is-down).
  2. On the hub, run `lsof -nP -iTCP:8769 -sTCP:LISTEN`. Nothing there: start the job that runs `sd db serve`.
  3. The ping works and the port times out: see [the firewall](troubleshooting-mac.md#the-firewall-blocks-an-upgraded-program). If that is not it, restart Tailscale on the hub.
- **Check.** `nc -z -G 3 hub.example.test 8769` exits 0 on the satellite, and `sd today` answers.

### Tailscale is down

- **You see.** `Tailscale is stopped`, `Tailscale does not name this node`, or `this node is not connected to the Tailscale control plane`.
- **Why.** Tailscale can stay off after a restart or an upgrade. After an upgrade, the old background program can also still run beside the new command.
- **Fix.** Run `tailscale up`. If it asks for more flags, use the full line that it prints. After a Homebrew upgrade, also run `sudo brew services restart tailscale`.
- **Check.** `tailscale status` lists both machines, and `tailscale version --daemon` shows one version for both parts.

### The hub closes the connection

- **You see.** `the peer closed the session` on the satellite, or `refused the peer` in the hub's log.
- **Why.** The hub admits only an untagged Tailscale machine of the same owner. The macOS firewall can also cut the connection after a Python upgrade.
- **Fix.** In the Tailscale admin console, check that both machines have the same owner and no tag. Then see [the firewall](troubleshooting-mac.md#the-firewall-blocks-an-upgraded-program).
- **Check.** `sd today` answers on the satellite. [Peer identity](sd-db-reference.md#peer-identity-on-the-tailnet) has the rules.

### Hub and satellite run different builds

- **You see.** `sd_db build mismatch: ... on this satellite, ... on the hub`.
- **Why.** One machine got an update first. The hub ran nothing, so no data changed.
- **Fix.** Run `repo-sync follow` on the satellite. If the message says that the hub's code is newer than its running server, restart `sd db serve` on the hub.
- **Check.** `sd today` answers on the satellite.

### A satellite has its own database

- **You see.** `this machine has both ..., which names the sd hub ..., and a local database at ...`.
- **Why.** `~/.config/sd/hub.json` makes the machine a satellite, but an `sd.db` file is there too.
- **Fix.** On the hub, remove `hub.json`. On a satellite, stop the dashboard and the jobs first. Then move the database away with its `-wal` and `-shm` files, because the newest changes can be in those:

  ```bash
  mkdir ~/sd-old-database && mv ~/.local/share/sd/sd.db* ~/sd-old-database/
  ```

  If `mkdir` says that the folder exists, use another name. Keep the folder until you know that it holds nothing you need.
- **Check.** `sd today` shows the hub's tasks.

### A command runs on the hub only

- **You see.** `... runs on the sd hub only; this machine reaches the database on ...`.
- **Why.** Some commands, such as `backup` and `migrate`, need the database file itself.
- **Fix.** Run the command on the hub.
- **Check.** It ends without this message there. [Hub-only verbs](sd-db-reference.md#hub-only-verbs) lists them.

### A write was cut off

- **You see.** `write transaction ... did not commit`, or `the outcome of write transaction ... is unknown`.
- **Why.** The connection to the hub dropped during a write.
- **Fix.** For `did not commit`, run the command again. For `unknown`, wait until the hub answers and look first: the write may be there.
- **Check.** `sd task show N` shows the change once. [A lost COMMIT](sd-db-reference.md#a-lost-commit-request_outcome) explains the two answers.

### The Codex sandbox blocks the hub

- **You see.** On a satellite, `sd` works in a terminal. Inside Codex it says that the hub is unreachable or that the name does not resolve.
- **Why.** Codex's sandbox blocks the network, and a satellite needs the network for each `sd` command.
- **Fix.** Let Codex reach the hub's host and port only, in its permissions profile. The `system` repository's machine setup writes that profile. Do not turn the sandbox off.
- **Check.** `sd today` answers inside a Codex session.
