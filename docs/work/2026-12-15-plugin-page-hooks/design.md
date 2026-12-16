---
title: Plugin pages declare their journal commands, uploads and settings rows
created: 2026-12-15
item: sd:13737
---

# Design: plugin page hooks

## Problem

A plugin page (sd:12087) brings its routes, HTML and reads. Four things it
needs still sat in core tables that name HOA and Home: the journal's
commands and Settle readers, the raw upload routes with their bounds, the
Settings rows, and the lookup of the hoa checkout. Deleting the core HOA and
Home code (sd:11260) would end all four for the plugins that replace it.

## Approach

`PAGE` is where a plugin declares. The manifest names the folder
(`dashboard.pages`), and each module's `PAGE` carries three more fields:

- `commands`: `command_journal.Command` rows. `run` is the page's own
  `Settle`, or the name of a core reader in `SETTLE`.
- `uploads`: `Upload(path, suffixes, limit)`, a raw route the server stages.
- `settings`: `Setting(key, text, pattern, lines, problems)`, a row Settings
  lists and saves.

The core pages declare through the same fields, so the core tables name no
page's hooks, and sd:11260 deletes each hook with its page.

The checkout lookup stays in the core, as `places.checkout`: Tasks, Queue,
Metrics, Chat and the sweep need it whether or not a plugin is loaded, and a
skipped plugin must not move HOA's rows to Personal.

Rejected: keys in `sd-plugin.json`. A Settle reader and a list parser are
code, so JSON would name functions to import: a second registry beside `PAGE`.

## Failure table

| Step | State moved | Failure | Recovery | Test |
| --- | --- | --- | --- | --- |
| load: check the declarations | none (in memory) | a command, upload or setting is outside the prefix, malformed, or takes a key another page holds | the plugin is skipped whole; Health names why; the others serve | `test_a_bad_declaration_skips_that_plugin_and_names_why` |
| load: a declaration claims what another owner holds | none (in memory) | a setting names a row the core keeps off Settings, a key a manifest's `config` declares, or a reserved prefix's key; an upload sits at another POST's address | the plugin is skipped; the owner's row and route stay as they were | `test_a_setting_takes_no_row_the_core_holds_off_the_settings_page`, `test_every_dashboard_row_the_core_names_is_held`, `test_a_setting_takes_no_key_a_manifest_declares`, `test_a_prefix_edited_to_a_reserved_one_is_a_manifest_error`, `test_an_upload_takes_no_address_another_post_answers` |
| record: after the action answered | log file, then `exec` note | the page's `runs`, `what` or `handle` raises | the action's answer is kept; stderr names the unrecorded command | `test_a_page_hook_that_raises_never_fails_the_command` |
| settle: read the run's end | `exec` note `ended` | the page's `look` raises, or returns no `(code, text)` | the record stays open and is read again; past the bound it ends unknown | `test_a_reader_that_fails_leaves_the_record_open` |
| resume: the server restarts with a run open | none | the record must find its reader again | the reader is found by the record's route, so a record from before this change ends too | `test_a_run_left_open_ends_after_a_restart` |
| resume: the plugin is gone or skipped | none | no page declares the reader | stderr names the route once; the record stays open for the next start, and ends unknown past the bound | `test_a_record_whose_plugin_is_gone_stays_open` |
| upload: stage the bytes | `staged/<sha256>` (atomic rename) | a suffix or size outside the page's bounds, or a cut-off upload | 400 or 503, nothing staged; a retry writes the same name | `test_an_upload_stages_within_the_page_s_bounds` |
| settings: save a row | one `setting` row | the row changed since the page read it, or the value has a problem | 409 or 400, nothing written | `test_settings_rows_list_save_and_refuse` |

## Acceptance criteria

- [x] With the core HOA and Home pages and modules gone, fixture plugins keep
      votes, uploads, journal settle and Settings rows (`test_v2_plugin_hooks`).
- [x] The core's journal, server and Settings tables name no HOA or Home hook.
- [x] A bad declaration skips its plugin alone, and Health names why.
