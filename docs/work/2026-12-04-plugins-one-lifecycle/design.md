---
title: One plugin lifecycle (add, update, remove, configure) for multi-plugin repos
created: 2026-12-04
item: sd:12087
---

# Design: one plugin lifecycle

## Problem

Today a plugin can be registered (`sd plugin add PATH`), listed (`sd plugin list`) and pinned (`sd plugin lock`). There is no way to update one, remove one or configure one from the dashboard.

- **No `update` or `remove`.** To drop a plugin, the operator edits the `plugins` list in the machine config by hand. Its settings rows (`<prefix>.*` in the workflow database, `config.<prefix>` in `config.json`) stay behind with no owner.
- **No plugin pages.** The dashboard reads no manifest. Plugin pages such as `v2/pages/hoa.py` are core modules, and `tests/test_operator_neutral.py` carries allow-list entries until they leave core (sd:11260, sd:11262). The `dashboard.tile`, `dashboard.tabs` and `dashboard.actions` keys still validate, but `dashboard/REFERENCE.md` records that the loader that read them was deleted after 2026-09-13.
- **Settings shows only core keys.** It lists `sd.*` (Fleet) and the dashboard's own rows. A plugin's declared `config` keys can be reached only through `sd config`.
- **No multi-plugin repo model.** The operator's plugin repo is platypeeps/sd-plugins, one subfolder per plugin (`koi/`, `hoa/`, `home/`), each with its own `sd-plugin.json`. Updating one plugin in that repo moves every plugin in it, and nothing models that.

## Requirements

1. `sd plugin add PATH` registers the plugin whose `sd-plugin.json` is at `PATH`, a subfolder of a checkout (`<checkout>/koi`). This already works; it stays path-only.
2. `sd plugin update [NAME]` moves the plugin's checkout to a new commit. It validates every registered plugin in that checkout and puts the checkout back on any refusal. With no `NAME`, it updates each registered checkout once.
3. `sd plugin remove NAME` takes a prefix or a registered root. It drops the registration, which also drops the plugin's pages and routes. It asks before deleting the plugin's keys in this machine's config; the shared database rows stay, since another machine may register the plugin (review of sd:12211).
4. `sd plugin list` stays as it is and adds `checkout` and `head` to each entry.
5. Settings gets a Plugins section. It reads each registered prefix's `sd config list <prefix> --json`, writes through `sd config set`, and shows a refused value's reason.
6. The dashboard builds its plugin pages and routes from each manifest. This is the mechanism sd:11260 needs to move HOA out of core.
7. A plugin in sd-plugins installs, updates and uninstalls with no core change.

## Assumptions

- The sd-plugins checkout already exists on disk (`~/repos/platypeeps/sd-plugins`). `add` does not clone, because repo cloning already has a home (machine-setup and the repo registry).
- Plugin code is the operator's own and registered by an explicit act. Running it in the dashboard process is inside the threat model, the same trust core `hoa.py` has today.
- After `add`, `update` or `remove`, the dashboard picks up the change on restart. The command prints the restart line. It adds no live reload.
- Two concurrent manual `sd plugin` runs are out of scope, per the threat model.

## Approach

**One checkout, many roots.** The registry keeps storing paths: one root per plugin, as today. A plugin's checkout is `git -C <root> rev-parse --show-toplevel`. Plugins whose roots share a checkout update together, and `update` names every prefix it moved. The commit is not recorded anywhere: the checkout's `HEAD` is the truth, which matches the registry rule "a path, not a copy".

**`update [NAME] [--commit SHA]`:**

1. Resolve `NAME` to its root, then its checkout. Refuse a dirty tree: a move would mix uncommitted work with the new commit.
2. Record `old = HEAD`.
3. `git fetch`.
4. With `--commit SHA`, `git checkout --detach <SHA>`, even at `HEAD`'s commit: a pin. Without it, fast-forward the branch HEAD is on to its upstream (`git checkout -B <branch> <upstream>`), so the next update still finds `@{u}`; a branch that does not fast-forward, or a detached HEAD, refuses and nothing moves.
5. For every registered root in that checkout, run the `add` validators against the manifest on disk. Also run `sd plugin lock --check` when an `sd-plugin.lock` exists.
6. On any refusal, put HEAD back on `old`, and the branch with it when step 4 moved it; name the refusal, and exit 1. Otherwise print `prefix: old -> new` for each plugin moved.
7. If the target already equals `HEAD`, skip steps 3 and 4 and validate only. That makes a re-run finish an interrupted update.

**`remove NAME`:**

1. Resolve `NAME` as a prefix or a registered root. A root whose manifest no longer reads is removable by path.
2. Count this machine's settings: `config.<prefix>` in `config.json`. The database rows `<prefix>.*` are the fleet's and stay: no record says which other machines register the plugin (review of sd:12211). The command names each kept row and its `sd config unset`.
3. Ask `delete N settings for <prefix> from this machine's config? [y/N]`. With no TTY, the answer is no, and the command prints how to delete them later.
4. Drop the file keys and the root from `plugins` in one atomic `write_config`, so an interrupted remove changes nothing.
5. Leave the checkout on disk. Kept rows come back with the plugin on a later `add`.

**Manifest pages replace `tile` and `tabs`.** `dashboard.pages` names a folder inside the plugin, checked by the existing `safe_relative` path rule. The folder holds page modules that define `PAGE`, their HTML and their `static/` files.

- The dashboard reads `sd plugin list --json` at start. It runs `pages.collect()` over each plugin's folder, so the `Page`, `Api` and `Read` contract is the one core pages use. sd:11260 then moves `hoa.py`, `hoa_*.py` and `hoa.html` into `sd-plugins/hoa` without a rewrite.
- A plugin's routes must sit under `/<prefix>` and `/api/<prefix>/`. Prefix uniqueness then makes routes unique between plugins.
- At load, the dashboard skips a plugin page and shows its reason on Health when:
  - its route collides with a core route;
  - its module fails to import;
  - its manifest carries a `manifestError` or `dashboardError`.

  The other pages keep serving.
- `tile` and `tabs` are deleted: nothing has read them since the loader was deleted. `actions` is untouched.

**Settings Plugins section.** One group per registered prefix lists each declared key with its value, source and description. A pattern made of words gets a select, as in Fleet. A set runs `sd config set <prefix>.<key>`, and a refusal comes back as 400 with sd's reason. This reuses `settings_screen`'s Fleet code path (`_sd`, `SET_LINE` widened from `sd\.` to `<prefix>\.`). It needs no new store and no new validation: the manifest's `pattern` is the validation.

**Rejected alternative.** One shared `sd plugin` git ref per plugin (a commit recorded in config), so plugins in one repo could sit at different commits. One checkout can hold only one `HEAD`, so this would need a worktree per plugin. That adds a state store for a need nobody stated.

## Non-goals

- Moving HOA, koi or home pages out of core. That is sd:11260; this item ships only the mechanism.
- Cloning a plugin repo from a slug inside `add`.
- Live reload of plugin pages without a dashboard restart.
- Plugins at different commits of one repo.
- Deleting a plugin's checkout or its stored records (`sd store` rows) on remove.
- Rules that span two config keys. These stay with the plugin, as `validate_config` says.

## Failure table

| Step | State moved | Failure | Recovery | Test |
| --- | --- | --- | --- | --- |
| add: validate, then write `plugins` | `config.json` `plugins` (atomic rename) | crash before the rename | nothing changed; re-run `add` | existing `test_sd_plugin` add tests |
| update: checkout to new commit | checkout `HEAD` | crash after the checkout, before validation | re-run `update`: target equals `HEAD`, so it validates only and rolls back on refusal | test stops after the checkout, re-runs, and asserts the rollback to `old` on a bad manifest |
| update: validate the siblings | none (read) | the new commit breaks plugin B while A is fine | the whole checkout goes back to `old`; the refusal names B | two-plugin fixture where B's new manifest has an unknown key; asserts `HEAD == old` and exit 1 |
| update: rollback checkout | checkout `HEAD` | rollback fails (for example, the tree changed underneath) | exit 1 names `old` and the `git checkout --detach <old>` command; `list` shows `manifestError` | fake git failing the second checkout; asserts the message names `old` |
| update: dirty tree | none | uncommitted changes in the checkout | refuse before moving | fixture with a modified file; asserts refusal and unchanged `HEAD` |
| update: fast-forward the branch | branch and checkout `HEAD` | the branch has commits its upstream lacks, or HEAD is detached with no `--commit` | refuse before moving; a refused update puts the branch back with `HEAD` | `test_sd_plugin` fast-forward, pin and cut-off cases |
| update: re-run after a target deleted a sibling | none (read) | the cut-off target removed a registered root's folder, so the listing names no checkout for it | every root the journal records, and every registered root gone from under the checkout, is validated; a missing one refuses and the checkout goes back | `test_sd_plugin` deleted-root cases |
| remove: one write | `config.<prefix>` and `plugins` in `config.json`; no database row | crash before the write | nothing moved; a re-run asks again | `test_a_remove_cut_off_before_its_write_changes_nothing` |
| remove: drop registration | `config.json` `plugins` | crash before the rename | registration unchanged; re-run | atomic-write test (existing `write_config`) |
| remove: operator answers no or has no TTY | registration only | rows left without a registration | re-`add` restores them; the printed command deletes them | stdin `n` and no-TTY cases; asserts the rows are still present |
| plugin repo moved | none | registered root missing | `list` shows UNREADABLE; `remove <old path>`, then `add <new path>`; settings rows carry over by prefix | fixture moves the checkout; asserts remove by path works and re-add reads the old row |
| manifest no longer reads | none | `sd-plugin.json` invalid after a pull outside `update` | `list` shows `manifestError`; the dashboard skips its pages and shows the reason on Health; `update` rolls back | dashboard test: a broken plugin is skipped, the other plugin's page serves, Health names it |
| dashboard load: page import | in-memory page registry | plugin module raises on import, or a route collides with a core route | that plugin's pages are skipped and the reason shows on Health; core pages and other plugins serve | dashboard test with a raising module and a `/tasks` route |
| dashboard load: read HTML and static files | in-memory page bytes, read with the routes | a file does not read (permission, encoding), or the checkout moves after the start | that plugin is skipped and named on Health; a moved checkout serves the bytes loaded with its routes until a restart | `test_v2_plugins` unreadable-file and moved-file cases |
| Settings set | database row `<prefix>.<key>` | value fails the pattern, or sd runs past `SD_SECONDS` | 400 with sd's reason, or 504 `unknown` and a re-read (the Fleet contract) | `test_v2_settings` plugin case: a bad value returns 400 with the pattern |

## Slices

1. **CLI.** `sd plugin update` and `remove`; `checkout` and `head` in `list --json`; `dashboard.pages` validation; `tile` and `tabs` deleted. Leaves every machine with the same dashboard plus working lifecycle verbs.
2. **Dashboard.** Plugin page loading from `dashboard.pages`, Health rows for skipped plugins, and the Settings Plugins section. Updates `dashboard/sd_dashboard/v2/help.md` with the Plugins section and plugin pages. Uses `hallmark` first. Leaves core pages unchanged; a plugin page appears only once a manifest declares `pages`.

## Acceptance criteria

- [ ] **Lifecycle test.** `tests/test_sd_plugin.py` builds a temp git checkout with `alpha/` and `beta/` plugins. It runs `add` on both, commits a manifest change, runs `update alpha`, then `remove alpha` and `remove beta`. Result: exit 0 for each command; `list --json` shows both at the new `head` after the update; `plugins` is empty at the end.
- [ ] **No core change.** That test's fixture touches only temp paths. `git status --porcelain bin lib dashboard` is empty after `make test SUITE=plugin`.
- [ ] **Bad update rolls back.** The two-plugin fixture with a broken `beta` manifest at the new commit gives exit 1 naming `beta`, and `HEAD` equals the old commit.
- [ ] **Remove asks first.** `remove` with stdin `n` leaves the `<prefix>.*` rows. With stdin `y`, `sd config list <prefix>` refuses with "no plugin registered".
- [ ] **Settings shows and validates.** A `test_v2_settings` case with two registered fixture plugins renders both groups with their declared keys. A value that fails a key's `pattern` returns 400 naming the pattern; a valid value returns 200 and the row reads back.
- [ ] **Pages from the manifest.** A dashboard test serves a fixture plugin's `/<prefix>` page and `/api/<prefix>/x` read from its `dashboard.pages`. A second plugin whose module raises is skipped and named on Health.
- [ ] **Full suite.** `make check` passes at the final head.

## Risks

- **Plugin code runs in the dashboard process.** A plugin read that hangs holds a request slot as a core read would. This is accepted: it is the same as `hoa.py` today, and the read slot's `release` contract applies.
- **A dashboard restart is needed after each lifecycle verb.** A missed restart serves old pages. Health's existing served-commit row is extended with each plugin's loaded head, so a stale load is visible.
- **One commit moves every plugin in the repo.** Updating `koi` also moves `hoa`. This is accepted and named in `update`'s output: it is what one repo means.
- **Pass evidence.** The update's validation pass is tied to the checkout `HEAD` it read. A later move outside `update` is caught by `list`'s per-read validation, not by a recorded pass.
