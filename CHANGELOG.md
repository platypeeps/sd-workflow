# Changelog

What changed for a person who uses sd, newest first.
Versions follow the tags of this repository; each tag has a release on GitHub with its full list of changes.

## Unreleased

### Start

- One command sets up a machine that stands alone: `python3 bin/sd_install.py --solo [PATH]`.
  It installs the commands, creates the workflow database, files three first tasks and writes the dashboard's local config.
  It adds no scheduled job.
- `dashboard/dashboard.sh serve` runs with the `python3` on `PATH` when the checkout has no `.venv`.
- Today shows a Get started panel while no repository is registered.
- The documentation site is in `docs/`: a quick start, a dashboard tour, a plugin guide and a page on machines.

### Plugins

- `sd plugin new PATH` writes a starter plugin: a manifest, one dashboard page and its script.
- A manifest may carry `name`, what the plugin is called where it is listed.
- A manifest may carry `channels`, the ways the plugin delivers a message to you.
- A plugin page says where it sits in the sidebar: in a group, after or before an entry, or under one.
- A plugin that stands for an area carries its own repository list in its `repos` setting.
- A plugin page can add rows to the Tickets dashboard.
- Settings shows what an install or an update brings in before it runs: the commit, the files that change, the files that run and the commands the manifest declares.
- Install and Update pick a version. Latest follows new commits; a tagged version stays pinned.

### Dashboard

- Each dashboard that lists rows of several areas has an Area filter at the left of its toolbar: all areas, your own, or one plugin's.
- The sidebar lists dashboards by name in each group, and Settings can reorder them.
- Settings has General, Sidebar and Plugins, with one entry per installed plugin under Plugins.
  The Sidebar view reorders entries and sub-entries; the sidebar and the right panel resize by dragging.
- The GitHub and Contributions pages left the core for the GitHub plugin: one GitHub dashboard, with Checkouts and Repos under it.
- Intake is now Skills, and Issues is now Tickets. `/intake`, `/contributions` and the core's `/github` are gone, with no redirect.
- Learning lists books, articles, courses and videos together, with a filter by kind.
- Management opens on Machines: the hub over its satellites, each with its state and its last refresh.
- Lists that mix kinds of rows have a filter by kind.

### Notifications

- `sd notify TITLE [BODY]` sends one message through each channel a plugin declares, and records it.
- Activity lists each notification, the channel it went through and whether it arrived.

## 2.0.0 and earlier

See the releases on GitHub for each tagged version.
