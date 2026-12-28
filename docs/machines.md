---
title: Machines
nav_order: 5
---

# Machines: one, or a hub with satellites

sd runs on one machine with no extra setup.
A second machine joins as a satellite of the first, which then acts as the hub.
Start with one machine. This page says what a second one costs and when it pays.

## One machine

A single machine is its own hub.

- The workflow database is one file, `~/.local/share/sd/sd.db`. Every `sd` command opens that file.
- It needs no `sd db serve`, no Tailscale and no `~/.config/sd/hub.json`.
- Leave `sd.hub_name` and `repo.lane_host` unset. Every lane then runs on this machine.

`python3 bin/sd_install.py --solo` sets this up. The [quick start](quickstart.md) walks through it.

## What `--jobs on` adds

After `--solo`, nothing runs on a schedule. You start each build, review and merge yourself.

```bash
python3 bin/sd_install.py --jobs on
```

On macOS, this loads two launchd jobs. Together they run builds and merges unattended:

- The dispatcher's job runs `sd builds dispatch`, which starts the queued builds.
- The lane's job runs `sd-ship lane run`, which gates and merges what they deliver.

Some facts to know before you turn it on:

- Each start reads `~/.config/shell/env.sh`.
  Export `CUSTOM_CLAUDE_CODE_OAUTH_TOKEN` there to give the builders their Claude login.
- It refuses while another job already runs the dispatcher or the lane.
- It schedules no backup. Run `sd db backup` yourself, or from a job of your own.
- Merge permission is one setting per repository, `repo.runner_merge`.
  The [README](https://github.com/platypeeps/sd-workflow#standing-operator-authorization) says how to record it.

`python3 bin/sd_install.py --jobs off` unloads the two jobs and removes them.

## A hub with satellites

The hub is the one machine that holds the database. A satellite holds none.
It sends every database request to the hub over the tailnet.

On the hub, a listener serves the database on port 8769:

```bash
bin/sd db serve
```

It admits only an untagged Tailscale node of the same owner. A launchd job keeps it running.

On a satellite, one file names the hub, `~/.config/sd/hub.json`:

```json
{"hub": "hub.example.test", "port": 8769}
```

`python -I -m sd_db.satellite --hub HOST --apply` writes that file.
The `system` repository's machine setup installs both halves: the hub's listener job and the satellite's connection.

A satellite behaves differently in a few ways:

- A machine is a hub or a satellite, never both. `hub.json` beside a local `sd.db` refuses with `HubConflict`.
- When the hub does not answer, a command refuses with `HubUnreachable`. It creates no local database.
- Hub and satellite must run the same build. The hub refuses any difference with `BuildMismatch`.
- Some verbs run on the hub only, such as `backup`, `restore`, `init` and `migrate`. Elsewhere they refuse with `HubOnly`.
- `--solo` refuses on a satellite.

[Troubleshooting a hub and its satellites](troubleshooting-hub.md) has the fix for each refusal;
[Troubleshooting](troubleshooting.md) covers the rest.

### Where a repository builds and merges

Every repository starts on the hub. `repo.lane_host` moves one repository's merge lane to another machine:

```bash
bin/sd db repo lane-host ~/code/my-repo build-2
bin/sd db repo lane-host ~/code/my-repo hub
```

The value is the machine's short host name, in lower case.
The machine that hosts a repository gates and merges it. The queue stays in the hub's database.
The GitHub plugin's Repos page in the dashboard does the same move, on the repository's page.

A satellite over its load cap claims no build, and its queued builds wait.
With `sd config set sd.overload_fallback 1`, the hub builds them when it has the repository checked out.

### The hub role

`sd.hub_name` names the machine that holds the hub role. `bin/sd db fence` says whether this machine holds it.
The fence stops an old hub that returns after a failover from writing to its own stale database.
With `sd.hub_name` unset, the fence reads `off` and stops nothing, which is right for one machine.

## When a second machine is worth it

A second machine pays in these cases:

- **Access.** Some repositories need a machine with access the hub lacks, such as a work network.
  Move their lanes there with `repo.lane_host`.
- **One record, two desks.** You work at both machines and want one task list.
- **Load.** Builds on one machine slow your own work, and a second machine can take a set of repositories.

It costs this:

- Tailscale on both machines.
- The hub must be up. A satellite's `sd` commands refuse while it does not answer.
- Both machines must stay on the same build of the pack.
- The `system` repository, for the setup of the hub's listener and the satellite's connection.

If none of the three cases is yours, stay on one machine.

## Reference

- [The workflow database](sd-db.md): the one-machine facts.
- [One hub, many satellites](sd-db-reference.md#one-hub-many-satellites-serve-and-hubjson): `serve`, the fence and `hub.json`.
- [Refusals](sd-db-reference.md#refusals): each refusal a satellite can meet.
- [Lane host](sd-db-reference.md#lane-host): the rules of a lane move.
