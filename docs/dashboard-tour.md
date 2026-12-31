---
title: The dashboard
nav_order: 3
---

# The dashboard

The dashboard is a local web page over the workflow database.
It reads and writes the same records as the `sd` command line.
This page walks the sidebar from top to bottom, then covers the filters.

Start it with `dashboard/dashboard.sh serve` and open `http://127.0.0.1:8767`.
The [quick start](quickstart.md) has the details.

## The sidebar

The sidebar has five groups, then Settings and Help:
Now, Work, Knowledge, Areas and Fleet.
Each entry is one dashboard. Most have a `g` shortcut, shown beside the name: `g t` opens Today.

### Now

What needs you, and what waits on a ruling.

- **Today**: what is going on, then what needs you. It is always first.
  Its views are Needs you, Queue, Since yesterday and Timeline.
  The Queue has three forms, picked in the View dropdown: Table, Flow (one column per stage) and Stages (what needs you, then one bar per repository).
  - **Briefs**: the routine briefs, new first. Mark one read, or mark all read.
    The Topics button opens the research topics the briefs follow, at `/briefs/topics`.
    It is a built-in plugin, off on a new install: Settings, under Plugins, turns it on or off.
- **Decide**: the questions and rulings that wait on you, and the Ideas and Followups queues. It is a built-in plugin, off on a new install: Settings, under Plugins, turns it on or off.
- **Messages**: the Slack messages that the watchers flagged. It is a built-in plugin, and Slack, which feeds it, is another. Both are off on a new install: Settings, under Plugins, turns each on or off.

### Work

The work items and where they stand.

- **GitHub**: your pull requests, open and recently merged, and the contributions you owe or wait on.
  It comes from the GitHub plugin, which adds two sub-entries:
  - **Checkouts**: the worktrees, merged branches and missing checkouts of this machine, with their cleanup.
  - **Repos**: the repository table and each repository's settings.
- **Tickets**: the tickets assigned to you, filed by you or watched. A plugin can add the tickets of its own tracker.
  It is a built-in plugin: Settings, under Plugins, turns it off.
- **Tasks**: every item except ideas and your followups, with its notes, status and controls.
  Each item also has its own page at `/items/<n>`.
- **Research** and **Writing**: the research repositories, and each writing piece with its stage.

### Knowledge

What you keep and read.

- **Files**: what is made and kept. It has four sub-entries:
  - **Designs**: the drawn pages of your design checkout. It is a built-in plugin: Settings, under Plugins, turns it off.
  - **Documents**: every document and generated report on disk.
  - **Learning**: one list of books, articles, courses and videos. Its built-in plugin is Vault: Settings, under Plugins, turns it off.
  - **Studio**: the creative projects and their files.
- **Notes**: the last seven days, with merges, items and, while Vault is on, the daily note. It is a built-in plugin: Settings, under Plugins, turns it off.
- **Skills**: the skills the pack ships, and the repositories watched for ideas. It is a built-in plugin: Settings, under Plugins, turns it off.
- **Watches**: the company and product watches.

### Areas

An area groups the rows that belong together, such as the rows of one set of repositories.

- **Personal** is built in and always there. It holds every row that no other area claims.
  Its page is an Overview with links to Tasks, Ideas, Followups, Briefs, Reports and Tickets, each opened on Personal's rows.
- Every other area comes from a plugin. The area exists only while its plugin is installed.

[Plugins](plugins.md) says how a plugin declares an area and its repositories.

### Fleet

The state of the machines and the jobs.

Each entry answers one question. A plugin can add its own pages under one.

- **Activity**: what happened? The merges, runner work and jobs of the last 24 hours. It is a built-in plugin: Settings, under Plugins, turns it off.
- **Jobs**: what runs on a schedule, and what did it say? Its views are Reports, Schedules, Facets and Cadence. It is a built-in plugin: Settings, under Plugins, turns it off.
- **Machines**: are the machines well? Its views are Overview (the hub and its satellites), This machine, Services and Sessions. It is a built-in plugin: Settings, under Plugins, turns it off.
- **Metrics**: what does it cost, and how fast is it? Spend, delivery flow, review quality, cost and attention, and the settled contributions. It is a built-in plugin: Settings, under Plugins, turns it off.

### Settings and Help

- **Settings** has three views: General, Sidebar and Plugins. Each installed plugin has its own view under Plugins.
  You install a plugin there, from a plugin repository or from a folder on the machine.
- **Help** is the long reference: the commands, the configuration and the recovery steps.

### Entries that need a plugin

Research, Writing, Watches and Studio have a sidebar entry in the core.
Each opens a page only while its plugin is installed.
A plugin page that names no place in the sidebar sits in a Plugins group, before Fleet.

## The order of the entries

The dashboards of a group are in alphabetical order, with two exceptions:

- The core puts an entry first. Today leads Now.
- A plugin page names the entry it follows or leads.

You can set your own order. Open Settings, then Sidebar, and move a dashboard up or down in its group. An entry's sub-entries move the same way: they start with Overview, then follow by name.
The order is kept in the workflow database, so every browser shows it.
"Use the default order" puts it back.

## Sub-entries and widths

An entry's views and its sub-entries are one list, in alphabetical order. The list shows while the entry is open.
Drag the edge of the sidebar, or of the details panel on the right, to set its width. Settings, General puts both back.

## Filters

### The bar on every list

Each page with a table has one bar in its toolbar.

- Type to filter the view that shows. Each view keeps its own filter text.
- Press `/` to put the cursor in the bar. Press Esc to clear it.
- The same bar captures a task or asks a question. It guesses which from your text.
  At the end of the field, the right arrow key takes the next reading.
- A `?q=` value in the address sets the filter when the page loads.

Documents, Research, Skills, Tasks and Writing keep a bar of their own.

### Columns

Every table sorts by its column headers.
A table with enough rows also has a "Filter by column…" pick, which lists the values of each column.
Each active filter shows as a chip. Remove the chip to remove the filter.
Group rows fold, and a table with groups has Expand all and Collapse all.

### Areas

A dashboard that lists rows from several areas has a dropdown at the left of its toolbar.
It offers All areas, Personal, then each area by name.
The choice is kept per dashboard, in the browser.

### Kinds

Learning holds books, articles, courses and videos in one list.
Its Kind pick filters the list by media type.
