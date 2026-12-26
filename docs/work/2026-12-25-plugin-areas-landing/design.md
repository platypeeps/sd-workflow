---
title: Land the dashboard's plugin areas, the pack first, then each plugin repository and the registry
created: 2026-12-25
item: sd:15785
branch: test/sd-15785-merge
---

# Design: plugin-areas-landing

The preview of pack sd:15772 built plugin areas beside the live dashboard. This page orders its landing (pack sd:15785).
Operator rulings: old addresses get no redirect, commits stay local until landing, and the docs site goes public at landing.

## Problem

The preview spans eight repositories and one machine config file. None of it is pushed.

- The pack branch changes 143 files: about 8800 lines added and 2000 removed.
- Plugins register areas, pages, settings views and sidebar entries. The GitHub and Contributions pages left the core.
- The live registry holds 10 plugins. The preview's holds 19, with one prefix renamed, one plugin moved and the print root replaced.
- The preview serves from its own copy of the registry, against the live database.

Landed in the wrong order, a step breaks a working machine:

- The pack on origin/main refuses a manifest key it does not know, such as `name` or `channels`.
- A registered root with no manifest makes `sd store` refuse every kind.
- `sd plugin update` refuses a commit that removes a registered root, and puts the checkout back.

## Approach

Land the core, then the plugins, then move the registry. The slices below give the order and what each leaves working.

**Prefix rename.** No verb renames a prefix, and `sd plugin update` refuses a changed one. So the rename of `work` is a remove and an add.
This page writes the new prefix as `<new>`: the pack names no employer (`tests/test_operator_neutral.py`).
The work plugin's four values are database rows, `work.<key>`. The machine config file holds none of them.
The remove keeps the rows. The preview already wrote the same four values as `<new>.<key>` rows, so the add finds them.

**What a remove deletes.** `sd plugin remove` drops the registration from the machine config. It deletes no database row and no checkout.
It asks `delete N settings for <prefix> from this machine's config? [y/N]` only when the file holds keys this registration wrote.
The default is no, and no terminal reads as no. It names each shared row it kept.

**The moved plugin.** The newsroom plugin keeps its prefix and moves to the private plugin repository.
Its rows are items in the database (`store: db`), found by their kind and not by the plugin's root. They carry over.
`sd plugin add` refuses a prefix that is registered, so the old root goes first.

**The print plugin.** The live root is a library folder outside any repository, and its manifest declares four `dashboard.actions`.
The pack of this landing refuses that key: nothing ran an action, and a page's own route does the work now.
So the library root leaves the registry before slice 1, and slice 3 adds sd-plugins' `print/`, whose page reads the library through its `library` setting.
The library folder and its old manifest stay on disk. Between slice 1 and slice 3 there is no 3D-Printing page.
Rejected: keep the root and copy the page files into it, as the preview did. Its manifest would be refused, and the page files would sit outside any repository.

Rejected: one cutover that swaps the machine config file for the preview's. It moves seven checkouts and 19 roots at once, with no step to stop at.

## Non-goals

- No redirect from an old address: `/intake` and `/contributions` answer 404. The core serves no `/github`; the GitHub plugin does, from slice 3.
- No forge interface. It is a later item, after this landing.
- No verb that renames a plugin prefix.
- No change to how a satellite moves its plugin checkouts.
- No delete of the `work.<key>` rows while any machine registers `work`.

## Failure table

| Step | State moved | Failure | Recovery | Test |
| --- | --- | --- | --- | --- |
| Pack merge | hub pin, served build | A live plugin at its old head does not load on the new core | It is skipped alone and Health names why; the core and the other plugins serve | `test_a_check_that_raises_skips_that_plugin_alone` |
| Pack merge | served build | The plugin list does not read at the start | One skipped row; the core serves; restart | `test_a_list_that_was_not_read_is_one_skipped_row_and_core_serves` |
| Pack merge | satellite builds | A satellite's pack is behind the hub's | Its `sd` refuses `BuildMismatch` until `repo-sync.sh follow` reaches the hub pin | `test_the_hook_sees_the_mismatch_and_a_hook_that_returns_leaves_the_refusal` |
| Pack merge | none | The preview wrote rows before the merge: `dashboard.rail_order`, `<prefix>.watchers` and the new prefixes' keys | The old code reads none of them; a bad order line is a problem, and the rail keeps its default | `test_the_order_rows_lines_read_as_group_then_entries_and_a_bad_line_is_a_problem` |
| Squash the sd-plugins branch | local branch | The squash changes the tree | Compare its tree with the old tip's before the push; reset to the old tip | none |
| Push the sd-plugins branch | public remote | A commit with the private folder reaches the remote | No undo once public: push only the squash, after the log check in the criteria | none |
| sd-plugins merge | hub's plugin checkout | The merge removes `work/` while the registry names it | The hub's plugin step runs `sd plugin update`, which refuses and goes back; the old pages serve; each later update refuses until the remove | `test_an_update_to_a_commit_that_deletes_a_registered_plugin_s_folder_refuses_and_goes_back` |
| Remove `work` | machine config | The four `work.<key>` rows are under the old prefix | The remove asks nothing and keeps the rows; `<new>.<key>` holds the same values | `test_remove_keeps_the_shared_rows_another_machine_may_read` |
| Update sd-plugins by hand | hub's plugin checkout | Another registered root is gone at the new commit | The update refuses and names it; remove that root, then update | `test_a_registered_root_gone_from_the_checkout_refuses_an_update` |
| Add `<new>` and seven plugins | machine config | A manifest does not validate, or its prefix is taken | The add refuses and writes nothing | `test_a_second_registration_of_one_prefix_refuses` |
| Read `<new>.<key>` | none | A value is missing under the new prefix | `sd config get work.<key>` before the remove, `sd config set <new>.<key>` after the add | none |
| Remove the newsroom root | machine config | The remove deletes the plugin's rows or settings | It deletes neither: no prefix is recorded for this root, so it asks nothing | `test_remove_keeps_the_settings_of_a_registration_with_no_recorded_prefix` |
| Between that remove and the add | none | A job writes a record of the plugin's kind | `sd store` refuses, as no plugin declares the kind; the job's next run writes it | `test_a_kind_needs_exactly_one_declaring_plugin` |
| Add the private root | machine config | The rows do not come back under the new root | They are read by kind; the add names the same prefix | `test_a_moved_checkout_is_removed_by_path_and_its_rows_carry_over` |
| Newsroom merge | hub's plugin checkout | Its manifest leaves while its root is still registered | The plugin step refuses the update; after a pull by hand `sd store` refuses every kind, so remove the root by its path | `test_an_unreadable_plugin_refuses_because_it_may_declare_the_kind` |
| Print library root | machine config | The root is still registered when the pack lands, and the pack refuses its `dashboard.actions` key | `sd plugin list` names the manifest and the key; `sd plugin remove print`, and slice 3 adds `print/` | `test_dashboard_actions_refuse_now_that_nothing_runs_one` |
| System manifest | hub pin | A machine reads `name` or `channels` with the old pack | The old pack refuses the key; land it after the pack, and satellites follow both pins | `test_an_unknown_key_refuses` |
| On-call merge | satellite lane | A hub session cannot enqueue it | A session on the lane host enqueues; the old page serves until then | none |
| Satellite registry | satellite's machine config | A satellite still registers `work`, and runs no plugin step | By hand there: remove, update, add; the `work.<key>` rows stay until then | `test_remove_on_a_satellite_whose_hub_is_down_still_removes` |
| Delete the `work.<key>` rows | database rows | `sd config unset --shared` refuses once no machine registers `work` | Unset them on the last machine, before its remove | `test_the_named_unset_deletes_a_shared_row_while_the_plugin_is_registered` |
| Publish the docs site | repository's Pages setting | The site does not build from `docs/` | The dashboard does not depend on it; fix `docs/_config.yml` and push | none |
| Remove the preview | server, network share, worktrees | A worktree holds a commit that did not land | List each branch's unmerged commits first; keep a worktree that has one | none |

## Slices

Each slice names what works after it and what waits for the next.

1. **Pack PR.** `feat/sd-15778` lands first; this branch merges origin/main and lands as one PR.
   The library root of the print plugin leaves the hub's registry first (`sd plugin remove print`).
   The hub pin moves, the dashboard restarts, and satellites follow. The 9 other live plugins load, none skipped.
   Waiting: the GitHub page with its Contributions view, and the Checkouts and Repos pages. `/github` answers 404.
   Issues is named Tickets, and Intake is Skills at `/skills`. Help links the docs site, which answers 404 until slice 7.
2. **sd-plugins PR.** Squash to one commit, push, merge. The hub's plugin step refuses the new commit and stays on the old one.
   Waiting: every page of the last slice, and one attention line from the plugin step.
3. **Registry on the hub.** `sd plugin remove work`, `sd plugin update`, `sd plugin add` for `<new>`, `home` and the seven new folders, then a restart.
   `print` is one of the seven and takes the library root's place: 9 roots become 17 here, and slice 4 makes them 19.
   GitHub and the other public plugin pages are back. Waiting: the private plugins' pages.
4. **Private plugin repository.** Merge by hand; it has no local gate. Add its two new plugins.
   Remove the newsroom root, then add the private one. This slice precedes the newsroom merge.
5. **Writing, studio and newsroom repositories, and the system manifest.** Each lands through its lane. Their roots keep their paths.
   The hub's plugin step moves the three checkouts; the hub pin moves system. Until then their old pages serve.
6. **On-call plugin.** Its lane runs on a satellite, so a session there enqueues it. The hub's plugin step then moves the hub's checkout.
7. **Docs site, then the preview.** Publish GitHub Pages from `docs/` on main; Help links it since slice 1.
   Stop the preview server, remove its network share and worktrees, and move each satellite's registry.

A satellite serves no dashboard. `repo-sync.sh follow` moves its system and pack checkouts to the hub pin.

## Acceptance criteria

- [ ] `make check` exits 0 on the landing head, after it merges an origin/main that holds pack sd:15778.
- [ ] Before the push, `git log origin/main..HEAD --oneline` in sd-plugins prints one commit, and `git diff <old tip> HEAD` prints nothing.
- [ ] `git log origin/main..HEAD --name-only` there names no path outside the public plugin folders.
- [ ] After slice 4, `sd plugin list` on the hub shows 19 plugins, none `UNREADABLE`, and no `work`.
- [ ] Health lists 0 skipped plugins, and each plugin's loaded commit is its checkout's head.
- [ ] `sd config list <new>` shows a value from `[database]` for each key the work plugin had.
- [ ] `sd store list` prints the same count of the newsroom plugin's rows before slice 4 and after it.
- [ ] Each route `dashboard/dashboard.sh pages` lists, and each plugin page, answers 200. `/intake` and `/contributions` answer 404, and `/github` answers 200 from the plugin.
- [ ] The docs site answers 200 at the address Help links, and its four header pages open.
- [ ] No process listens on the preview's port, and its worktrees are gone.

## Risks

- Accepted: one review covers about 8800 lines. `make check` ties its pass to the landing head, not to the preview's.
- Accepted: the GitHub views are missing from slice 1 until slice 3. Tickets and Today keep the GitHub reads.
- Accepted: the squash rewrites 15 local commits. The tree comparison ties the squash to the branch that was tested.
- Accepted: the load check of the live plugins ran at their heads of today. A plugin that moves before the merge is not covered.
- Accepted: the preview's rows are already in the live database. Nothing removes one that no plugin reads.
- Accepted: between slices 2 and 3 the plugin step reports a refused update on each new upstream commit.
- Accepted: no 3D-Printing page between slice 1 and slice 3.
- Accepted: Help's link to the docs site is dead from slice 1 until slice 7.
- Accepted: no test stops a push of the unsquashed branch. The log check in the criteria is by hand.
