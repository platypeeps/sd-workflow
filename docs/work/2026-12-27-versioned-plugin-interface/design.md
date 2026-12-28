---
title: Versioned plugin interface, on the manifest's `interface` key
created: 2026-12-27
item: sd:15848
---

# Design: versioned-plugin-interface

## Problem

A plugin and the pack live in two repositories and move at two times.
Nothing says which pack contract a plugin was written for.
A mismatch shows as an import error or an unknown manifest key. Neither says which side to update.
The plugin guide, `docs/plugins.md`, does not list what changed between contracts.

What the repository has today:

- The manifest already accepts `interface` (`MANIFEST_KEYS` in `lib/sd_pack/sd_main_manifest.py`).
- Only `compute_lock` in `lib/sd_pack/sd_main_plugin.py` reads it. It pins the integer in `sd-plugin.lock`. No code compares it with the pack.
- `tests/test_sd_plugin.py` leaves `interface` out of `test_every_key_in_the_vocabulary_is_validated`, because any integer passes.
- `dashboard/tests/test_plugin_surface.py` pins the names that plugins import, and keeps old names in `ALIASES`.

## Requirements

From the item:

1. A manifest names the interface version it was written for.
2. The pack warns or refuses on a mismatch.
3. The plugin guide lists the changes per version.

From the repository:

4. One plugin's mismatch must not stop the other plugins, the store or the installer.
5. A refused `sd plugin update` puts the checkout back, as it does today.

## Assumptions

- The interface is what `docs/plugins.md` and `docs/domain-packs.md` describe: the manifest, the `Page` contract, the import table and the shared `/ui/` files.
- No registered manifest names an `interface` above 1. This is not verified. The builder checks it first (criterion 1).

## Approach

Give the existing `interface` key a meaning. Add no manifest key, command, flag, setting or store.

Two constants go beside `MANIFEST_NAME` in `lib/sd_pack/sd_main_base.py`:

- `INTERFACE = 1`: the version this pack is at.
- `INTERFACE_OLDEST = 1`: the oldest version this pack still serves.

One function, `validate_interface(manifest)`, goes in `sd_main_manifest.py`. It returns a warning or an empty string, or raises `Refusal`.

| Manifest's `interface` | Result | What the message says |
| --- | --- | --- |
| Equal to `INTERFACE` | Passes | Nothing |
| Left out | Read as 1, then judged by the rows here | It adds: the manifest names no `interface`, so it reads as 1 |
| From `INTERFACE_OLDEST` up to, not including, `INTERFACE` | Warns | Both versions, and the guide's Interface versions section |
| Above `INTERFACE` | Refuses | Both versions. Update the pack, or pin an older plugin commit |
| Below `INTERFACE_OLDEST` | Refuses | The versions the pack serves. Update the plugin, and see the guide |
| Not a whole number of 1 or more (`true`, `"1"`, `0`) | Refuses | The value, and the form to write |

### When the number changes

- **Addition:** no change. An older pack already refuses an unknown key by name.
- **Replacement, old form still works:** raise `INTERFACE`. Plugins on the old version warn.
- **Removal of the old form:** raise `INTERFACE_OLDEST` past the last version that used it. Those plugins refuse.
- **Break with no old form kept:** raise both in one PR.

Each PR that raises a number adds the guide row in the same PR.
Raise `INTERFACE_OLDEST` only after the plugin repository has moved.

### Where the check runs

| Place | Warning | Refusal |
| --- | --- | --- |
| `sd plugin add` (`add`) | One line on stderr, exit 0 | Exit 1, nothing registered |
| `sd plugin update` (`validate_root`) | One line on stderr, exit 0 | The checkout goes back, by the existing `roll_back` |
| `sd plugin list` (`describe`) | `interfaceWarning` in the JSON, a suffix in the text | `interfaceError` in the JSON, a suffix in the text |
| Dashboard start (`load` in `v2/plugins.py`) | Pages load | The plugin's pages are skipped, and Machines names why |
| Settings, installed plugins (`installed`) | Shown in the row's existing `problem` line | Shown in the same line |
| Settings, Available (`_offer`) | Not shown | Marked "Not installable", with the reason |
| `sd plugin new` | Not applicable | Not applicable. It writes the current `interface` |

`describe` also reports `interface`, the version it used.
The check runs before `validate_manifest_keys`. A newer plugin with a new key then hears "update the pack", not "unknown key".
`load` reads `interfaceError` before `manifestError`, for the same reason.

### Why `interfaceError` is its own field

`manifestError` on one plugin makes `sd_db.records` refuse the rules of every plugin's kinds.
It also makes `sd_install.py --user` refuse.
A version mismatch is not an unreadable manifest, so neither may stop for it.
So `describe` skips two checks for a plugin it refuses by interface: unknown keys, and the pages block.
While one such plugin is registered, `sd_install.py --user` removes no installed file: the manifest may list them under a key this pack does not know.
A manifest that also breaks another block's own rule still gets `manifestError`, as today.

### Documents

- `docs/plugins.md`: `interface` gets its own row in the manifest table and leaves the "notes of their own" line. The example manifest names it.
- `docs/plugins.md`: a new section, Interface versions, holds the rules above and one table: version, what changed, what to do. Row 1 is the contract the page describes now.
- `docs/domain-packs.md`: the `interface` row names `validate_interface` and links to that section.
- `dashboard/sd_dashboard/v2/help.md`: one line under Plugins says what a warning and a refusal mean.

### Rejected

- **A new key, such as `api_version`:** `interface` exists, and the lock already pins it.
- **A range or semantic version in the manifest:** the pack knows what it still serves. One integer is enough.
- **Refuse on any difference:** each bump would stop every plugin until it moved.
- **Refuse a manifest with no `interface`:** installed plugins without the key would stop for no defect.

## Non-goals

- No shims for old versions beyond the existing `ALIASES`.
- No change to `sd-plugin.lock`.
- No gate that detects a forgotten bump.
- No version for built-in plugins of pack sd:15816 beyond this same check. They move with the pack.
- No bump to 2 in this change.

## Failure table

| Step | State moved | Failure | Recovery | Test |
| --- | --- | --- | --- | --- |
| `sd plugin add` | `plugins` in the machine config | The manifest is too new, retired or malformed | It refuses before the config write | New: `test_add_refuses_an_interface_the_pack_does_not_serve` |
| `sd plugin update` | The plugin checkout | The new commit needs a newer pack | `roll_back` restores the old commit. A later update succeeds once the pack moved | New: `test_an_update_to_a_newer_interface_goes_back` |
| `sd plugin update`, cut off after the checkout | The checkout and its journal | The process stops before validation | The next update reads the journal, validates and goes back | New: `test_a_re_run_puts_back_a_cut_off_update_to_a_newer_interface` |
| The pack moves and raises `INTERFACE_OLDEST` | The pack checkout | An installed plugin is now retired | Its pages are skipped with the reason. Other pages, the store and the installer continue. Update the plugin and restart | New: `test_a_retired_interface_skips_that_plugin_alone` |
| The pack rolls back below a plugin's version | The pack checkout | The plugin is now too new | The same as the row above. Move the pack forward, or pin the plugin | New: `test_a_newer_interface_leaves_the_other_plugins_kinds_readable` |
| This change lands | The pack checkout | A registered manifest already names a number above 1 | Criterion 1 finds it before the merge. The plugin's correction lands first | The check in criterion 1 |

## Acceptance criteria

- [ ] 1. Before the build, read `interface` in each manifest that `sd plugin list --json` names, and in each manifest of the plugin repository. Every value is 1 or absent. The item's note quotes the result.
- [ ] 2. A test runs `sd plugin add` with `interface` at `INTERFACE + 1`, `0`, `true` and `"1"`. Each exits 1, and `plugins` is unchanged. On main each exits 0.
- [ ] 3. A test patches `INTERFACE` to 2 and calls `add` with `interface` 1, then with none. Each registers and prints one warning that names 1 and 2.
- [ ] 4. A test patches `INTERFACE` and `INTERFACE_OLDEST` to 2 and calls `add` with `interface` 1. It refuses, and the message names the guide.
- [ ] 5. A test gives a manifest a newer `interface` and an unknown key. The `add` message names the version, not the key.
- [ ] 6. The three update and cut-off rows of the failure table pass. After a refusal, `HEAD` is the old commit.
- [ ] 7. A loader test gives `load` one plugin with `interfaceError` and one without. The first is in the skipped rows with the reason, and the second serves its page.
- [ ] 8. A test registers two plugins, one too new. `rules_for` answers for the other's kind, and `plugin_payload` does not raise.
- [ ] 9. A DOM test draws a Settings plugin row with an interface warning. The row shows the text and still says "Loaded".
- [ ] 10. A Settings test offers a too-new manifest under Available. Its `why` starts "Not installable".
- [ ] 11. `sd plugin new` writes `interface` equal to `INTERFACE`, and `sd plugin add` of that folder prints no warning.
- [ ] 12. A test reads the version table of `docs/plugins.md`. Its versions are exactly 1 to `INTERFACE`.
- [ ] 13. `test_every_key_in_the_vocabulary_is_validated` passes with `interface` no longer left out.
- [ ] 14. `make check` exits 0.

## Build notes

- One PR in the pack. The plugin repository needs no change, as a manifest without the key reads as 1.
- Several update tests in `tests/test_sd_plugin.py` write `interface` 2 or 3 only to make a new commit. Change their `description` instead.
- The version table starts each row with a plain number. A module name in backticks there would match the row pattern of `test_plugin_surface.py`.
- The failure message of `test_every_name_plugin_code_imports_is_there` gains one clause: a removed name raises `INTERFACE_OLDEST`.

## Risks

- **Accepted:** a person can forget to raise the number. The surface test catches a removed import name, but not a changed behaviour.
- **Accepted:** a plugin can name a version it was not tested with. The number is the author's claim, not proof.
- **Accepted:** one refused plugin holds back every plugin in its checkout at update. That is today's rule.
- **Accepted:** a refused plugin's skills, channels and commands stay installed. Only its pages stop.
- **Accepted:** if the plugin repository moves first, the hub's update job reports one failure for that commit. The pack's move clears the cause.
- **Evidence:** the check judges the manifest on disk at that moment, against the constants of the pack that runs. Nothing stores a pass.

## Not verified

- No test ran. This page changes no code.
- The plugin repository was not read, so its `interface` values are unknown. Criterion 1 settles that.
- The hub's update job lives in another repository. Its behaviour here comes from `help.md`.
