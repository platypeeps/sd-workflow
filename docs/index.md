---
title: sd
nav_order: 1
---

# sd

sd is a workflow framework for one developer who works with coding agents.
It keeps tasks, notes and status in one local SQLite database, the workflow database.
Its commands check, review and ship a change, and a second model reviews what the first one wrote.
A local dashboard shows the same records as the command line.
Plugins add pages, settings and skills without a change to the core.

## Who it is for

- You work alone, on your own repositories, with one or more coding agents.
- You want one task list for every repository, and one place that shows what waits on you.
- You use macOS. The pack is built and tested there, and its scheduled jobs run under launchd.

It assumes one operator. The install grants no permission: you grant each one, such as the permission to merge.

## What you get

**The command line.** `sd` files and tracks work: `sd task add`, `sd today`, `sd task status`, `sd task note`.
Three more commands work on a change:

| Command | What it does |
|---|---|
| `sd-check` | Runs the repository's own `make check` target |
| `sd-review` | Sends the exact diff to a reviewer and prints its findings; it posts nothing |
| `sd-ship` | Reviews committed work, prepares its pull request and checks merge authority |

**The skills.** The installer renders the `sd-*` skills into the AI tools installed on the machine.
You type a skill, such as `/sd-next` or `/sd-review`, or you say its phrase, such as "what next".
With the skills plugin, `sd skill list` names the installed ones.

**The dashboard.** A local web page on `http://127.0.0.1:8767`.
It lists what needs you today, your tasks, pull requests, documents, reports and the state of the machine.
It binds to loopback: nothing outside the machine reaches it unless you set that up.

## Pages

- [Look first](quickstart.md#look-first-install-nothing): the dashboard with sample data, and nothing installed.
- [Quick start](quickstart.md): one machine, from zero to a working dashboard, with one command.
- [The dashboard](dashboard-tour.md): a tour by sidebar group, and how the filters work.
- [Plugins](plugins.md): how to write one and how to install one.
- [Machines](machines.md): one machine, or a hub with satellites, and what unattended jobs add.
- [Unattended Mac](unattended-mac.md): set up a Mac so agents and scheduled jobs run while nobody watches, and what that risks.
- [Troubleshooting](troubleshooting.md): each message you can meet, why it happens, the fix and how to check it.

## Advice

What we learned from daily work with coding agents. Each page works without `sd` too, and names the `sd` command where there is one.

- [Reviews that find real bugs](advice-reviews.md): a second reader, tests that fail first, and what should block.
- [Parallel agents without collisions](advice-parallel-agents.md): one worktree for each writer, one branch landed at a time.
- [Instruction files that agents follow](advice-instruction-files.md): one rule a line with its reason, and what to enforce instead.
- [One place for decisions and handoffs](advice-decisions.md): what to write down so the next session does not ask again.
- [Cost and usage limits](advice-cost.md): who pays, limits that stop a run, and how to use less.

## Reference

These pages go deeper. Read them when a page above points you there.

- [The workflow database](sd-db.md): one machine, and the index of the database reference.
- [Database reference](sd-db-reference.md): hub and satellites, refusals, lane hosts and the record kinds.
- [Domain packs](domain-packs.md): every manifest block a plugin may declare.
- [Advanced](advanced.md): many repositories, and a dedicated serving tree.
- [Providers](providers.md): reviewer roles and the controls of a reviewer entry.
- [Installation](installation.md): what the pack renders and writes, installer modes and commands.
- [Configuration](configuration.md): local models, security, modes, settings and standing permission.
- [Current architecture](current-architecture.md): the lane and gates, reviews and parallel work.
- [Tasks and contributions](tasks.md): task commands in detail and contribution records.

The dashboard's own Help page covers daily use: pages, machines, queue states and recovery.
Open Help in the sidebar, or read its
[source](https://github.com/platypeeps/sd-workflow/blob/main/dashboard/sd_dashboard/v2/help.md).
