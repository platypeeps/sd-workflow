---
title: "One sd config surface: a key registry, one resolver, env vars only override"
created: 2026-12-04
item: sd:11309
---

# Design: one sd config surface

## Problem

Settings live in five places today:

- **`SD_*` environment names, read wherever they are needed.** A scan of `bin/`, `lib/` and `dashboard/` on 2026-12-04 found about 70 names. They are read by `os.environ.get`, `env.get` and module constants such as `sd_gate_slots.POOL_VARIABLE`.
- **`providers.yaml`.** It holds provider identity. The `provider` and `bill` rows hold provider state.
- **Repo columns plus declarations JSON.** These hold per-repo policy. Owner presets (sd:11308) now sit on top of them.
- **Workflow-database setting rows.** These are fleet `sd.*` keys, plugin keys and the `dashboard.*` lists in `setting_rows.py`.
- **`~/.config` files.** `config.json` `config.sd.*` holds machine keys, and `<config>/<tool>/.env` is read by `sd_db.config.read_env`.

A partial surface already exists:

- `sd config get|set|unset|list <prefix>` is in `lib/sd_pack/sd_main_config.py`.
- `sd_lib.CORE_CONFIG` is a registry with `pattern` and `description` for each key.
- `FLEET_KEYS` separates database rows from `config.json`.

Three gaps remain:

1. **Defaults live only in prose.** The description says "Unset reads 3", and each reader repeats the literal.
2. **Env overrides have no resolver.** Each reader parses its own name. `sd config list` cannot show `env` as a source, so an override is invisible.
3. **Some env names are settings the registry does not know.** Examples are `SD_AWS_READ`, `SD_REPO_ROOT` and `SD_BASELINE_OWNERS`. Others have probably been set by nobody for a long time. Nothing tells these apart from process plumbing.

## Requirements

- R1. Every `sd.*` key has one registry entry: name, pattern (the type), default, scope (`fleet` or `machine`), optional `env` override name, and description.
- R2. One resolver, `sd_lib.setting(key, environ=None) -> (value, source)`. It answers in this order:
  1. The entry's `env` name, when set. Its value is checked against the pattern, and a mismatch is a `ConfigError` naming the variable.
  2. The database row for a fleet key, or `config.json` for a machine key.
  3. The registry default.
  - Source is one of `env`, `database`, `file` or `default`.
  - A failed database read raises `DatabaseUnreadable`, as `fleet_setting` does today. A failed read never falls back to the default.
- R3. `sd config list` with no prefix prints every core key and every registered plugin's keys. Each key shows its value, source and default.
  - `--json` keeps today's fields for each key and adds `default` and `env`. `settings_screen.py` reads that JSON and must keep working.
- R4. `sd config list` names an env var it no longer reads, as it already names a stale `config.json` line: "`SD_X` is set but not read: delete it."
- R5. No module outside the resolver module reads an `SD_*` name, except names on one allowlist. The allowlist is a dict in the resolver module, mapping each name to a one-line reason. It holds two kinds of name:
  - **Plumbing:** values a parent process passes to its child, hook off-switches, and stdout markers.
  - **Test fixtures:** everything under `lib/sd_db/testing/` and `tests/` is exempt by path.

## Assumptions

- A1. `pattern` is enough type information. No separate `type` field is added. The item's "type" is the pattern.
- A2. Per-machine keys (`gate_slots`, `tmp_disk`, `external_reviews` and the rest outside `FLEET_KEYS`) stay in `config.json`, and `sd config list` shows `source: file` (ruling #108894).
- A3. `providers.yaml` already works as an example plus a seed. The checkout copy is the example. The installed copy at `~/.local/share/sd/providers.yaml` holds identity, and rows hold state. `sd providers list` stays its surface (ruling #108895).
- A4. Per-repo policy (repo columns, declarations, `policy.owner.<owner>` rows from sd:11308) is not a key in this registry. `sd-db repo list` and the owner presets own it.
- A5. sd:11263 has landed:
  - `tmp_disk` unset means off.
  - `DESIGNS_ROOT` has no default.
  - This design keeps both; their registry default is "none".

## Approach

1. **Extend the registry.** Add `default`, `scope` and `env` to each `CORE_CONFIG` entry. `FLEET_KEYS` is derived from `scope == "fleet"`, so that list is deleted, not kept in sync by hand. Plugin manifests may declare `default`; they get no `env`.
2. **Replace the readers.** Add `setting()` in `sd_lib`. It replaces `core_setting`, `fleet_setting`'s callers, and each module's own env parse for registry keys: `SD_GATE_SLOTS`, `SD_GATE_LOAD_MAX`, `SD_REVIEW_SLOTS`, `SD_LANE_ROOT`, `SD_GATE_CACHE_GB` and `SD_GATE_SETTLE_SECONDS`. Each reader's literal default moves into the registry.
3. **Add the guard test.** It scans every file in `bin/`, `lib/` and `dashboard/sd_dashboard/` (Python, shell and JS) for the string literal `SD_[A-Z0-9_]+`. It fails on any name that is neither the resolver's nor on the allowlist. A string scan, not an AST walk, also catches names held in constants and passed through `env.get`.
4. **Classify every name.** Each name gets a registry key, a place on the allowlist, or deletion. The table below is the starting classification. Slice 2 confirms the setters.

**Rejected:**

- **Moving machine keys into host-qualified rows (`sd.gate_slots@<host>`).** This adds a key grammar and a migration for keys that only one machine reads. The dashboard cannot reach them today either. Revisit when a dashboard need appears (ruling #108894).
- **An AST-based env-read detector.** It misses names stored in constants and read through a mapping argument.

**Starting classification (2026-12-04 scan):**

| Class | Names | Action |
| --- | --- | --- |
| Override of a registry key | `SD_GATE_SLOTS`, `SD_GATE_LOAD_MAX`, `SD_REVIEW_SLOTS`, `SD_LANE_ROOT`, `SD_GATE_CACHE_GB`, `SD_GATE_SETTLE_SECONDS` | `env` field; read via resolver |
| Fallback a row replaced | `SD_NOTION_PRIVATE_FOLDER`, `SD_NOTION_TEAM_FOLDER`, `SD_NOTION_EXPERIMENTS`, `SD_NOTION_EXPERIMENT_TASKS`, `SD_BASELINE_OWNERS` (duplicates `sd.fleet_owners`) | Delete after the hub row check (failure table, step 3) |
| Operator setting not yet registered | `SD_AWS_READ`, `SD_REPO_ROOT`, `SD_REGISTER`, `SD_DB_BACKUP_ROOT`, `SD_WRITING_DESTINATIONS`, `SD_NOTIFY`, `SD_JEV_SHADOW_HOSTED`, `SD_MIRROR_QUEUE` | Register with `env`, or delete when the setter scan finds no setter |
| Plumbing (parent to child, hook switch) | `SD_AGENT_SESSION`, `SD_SESSION`, `SD_LANE_CHILD`, `SD_RUN_LOCK_FD`, `SD_BUILD`, `SD_BUILD_RUN`, `SD_BUILD_RESUME`, `SD_LOCAL_GATE`, `SD_CHECK_FORK`, `SD_GATE_POOL_SIZE`, `SD_RELEASE_TAG`, `SD_RELEASE_VERSION`, `SD_RESEARCH_TRIGGER`, `SD_HANDOFF_RESTORE`, `SD_ISSUE_GUARD`, `SD_SKILL_USE`, `SD_SKIP_RENDER`, `SD_SKIP_MIRROR`, `SD_MIRROR_DRY_RUN`, `SD_MIRROR_REQUEUE`, `SD_PUBLISH_FROM_WORKTREE`, `SD_DB_LIBRARY`, `SD_AI_COMMAND_PACK_PYTHON`, `SD_DASHBOARD_PYTHON` | Allowlist with a reason |
| Debug or test redirect | `SD_REVIEW_RAW_DIR`, `SD_GATE_CACHE_DIR`, `SD_GATE_CARGO_TARGETS`, `SD_GATE_SLOTS_DIR`, `SD_REVIEW_SLOTS_DIR`, `SD_GATE_SLOT_POLL`, `SD_DB_HUB`, `SD_FIXTURE_*`, `SD_HOME`, `SD_STATE` | Allowlist, or delete when only tests set it and a fixture argument can replace it |
| Not an env var | `SD_REPORT_ATTENTION`, `SD_FOLLOWED` (stdout markers), `SD_COMMAND`, `SD_SECONDS` (Python identifiers) | Allowlist as "marker"; identifiers do not match the string scan |

**Candidates for "nobody sets"** (the list the item asks for):

- `SD_MIRROR_QUEUE`
- `SD_GATE_CACHE_DIR`
- `SD_GATE_SLOTS_DIR`
- `SD_REVIEW_SLOTS_DIR`
- `SD_GATE_SLOT_POLL`
- `SD_DB_HUB`
- `SD_BASELINE_OWNERS`
- `SD_REGISTER`
- `SD_JEV_SHADOW_HOSTED`
- the four `SD_NOTION_*` names

This session could not read `~/repos/system` because the read was denied. Slice 2 deletes a name only after the setter scan finds no setter in any of these places:

- the system checkout
- `~/.config/shell/env.sh`
- `~/Library/LaunchAgents`
- every `<config>/*/.env`
- each satellite's machine-setup job report, which covers env and launchd

## Non-goals

- No change to provider identity storage or `sd providers` (A3).
- No change to per-repo policy storage or owner presets (sd:11308).
- No change to the `dashboard.*` list rows in `setting_rows.py`. They already are database rows, and plugin-style keys already list through their own prefix.
- No change to secrets in `<config>/<tool>/.env` (Notify, HA, Upload tokens). Secrets stay out of rows.
- No new command. `sd config list` gains an optional prefix only.

## Failure table

| Step | State moved | Failure | Recovery | Test |
| --- | --- | --- | --- | --- |
| 1. Readers switch to `setting()` | None. Each default moves from a reader literal to the registry | A registry default differs from the old literal, so behavior changes silently | Revert the commit; no data moved | `test_registry_defaults_match_readers`: one case per key, asserting the old literal equals the registry default |
| 2. Env override goes through the pattern | None | A value the old reader accepted now refuses (for example `SD_GATE_SLOTS=" 4"`), and every gate fails | `ConfigError` names the variable and the pattern; the operator fixes or unsets it | `test_env_override_invalid_names_variable`: invalid env gives an error containing the name, and `source == "env"` is never returned for it |
| 3. Fallback env deletion (`SD_NOTION_*`, `SD_BASELINE_OWNERS`) | The env value is no longer read | The hub has no row, so publish loses its Notion folder or the fleet stamp loses its owners | Precondition: `sd config list sd --json` on the hub shows `source: database` with a value for each key. If not, `sd config set` copies the env value first. After the change, `sd config list` names the unread variable (R4) | `test_list_names_unread_env`: env set, key deleted from the registry, output contains "is set but not read" |
| 4. Unset-name deletion | Code stops reading a name | A satellite sets it in launchd or env.sh, and its behavior reverts to the default | R4 line on that machine's next `sd config list`; machine-setup report; revert the commit | Same as row 3, plus the setter scan output quoted in the PR body |
| 5. Database read during resolve | None | Hub unreachable, so the resolver answers the default as if unset | `setting()` raises `DatabaseUnreadable` and never returns `default` after a failed read | `test_setting_db_unreadable_raises` with a `fleet_connection` stub that raises |
| 6. Env and row both present for a fleet key | None | Unclear winner: the operator sets a row, and env silently wins | Env wins (documented override); `sd config list` shows `source: env` and the row value under it | `test_env_beats_row_and_list_shows_both` |

## Slices

1. **PR 1: registry fields, `setting()`, `sd config list` with no prefix and `env` source, and the guard test.**
   - Readers of the six override keys switch to the resolver.
   - The allowlist starts with every other current name. Each reason reads "slice 2: register or delete" or its plumbing reason.
   - Every machine keeps today's behavior.
   - Update `dashboard/sd_dashboard/v2/help.md` if Settings shows the new `env` source.
2. **PR 2: unregistered settings and fallbacks.** Run the setter scan and quote it in the PR body. Then:
   - Register or delete each "operator setting" name.
   - Delete the fallbacks after the hub row check.
   - Delete the dead names.
   - The allowlist shrinks to plumbing, debug and marker names only.
   - A machine still setting a deleted name sees the R4 line.

## Acceptance criteria

- [ ] Guard test: add `os.environ.get("SD_PROBE")` to any `bin/` module, and `pytest tests/test_config_resolver.py` fails naming the file and `SD_PROBE`. Without the probe, it passes.
- [ ] `sd config list` (no prefix) prints every `CORE_CONFIG` key and every registered plugin key. Each shows a source from `default|database|file|env`. Checked by a test comparing the printed key set to `CORE_CONFIG` plus the manifests.
- [ ] `SD_GATE_SLOTS=3 sd config list --json` shows `gate_slots` with `"source": "env"` and `"value": "3"`.
- [ ] `settings_screen` tests pass unchanged against the extended JSON: `make test SUITE=dashboard` reports 0 failures.
- [ ] Failure-table tests 1-6 exist and fail before their fix: each PR's Test plan quotes the failing line.
- [ ] After PR 2, `rg -o '\bSD_[A-Z0-9_]+' bin lib dashboard/sd_dashboard | sort -u` lists no name outside the registry `env` fields and the allowlist.

## Risks

- **The setter scan is the only evidence a name is dead.** A setter outside the scanned places, such as a hand-run shell, loses its effect quietly. Accepted: the R4 line surfaces it at the next `sd config list`.
- **The string scan can flag a non-env literal**, for example a doc string. Accepted: the allowlist entry costs one line with a reason.
- **Moving defaults into the registry can drift from the descriptions' prose.** Mitigated: test 1 pins the defaults. Descriptions stop restating "Unset reads N" where `default` now shows it.
- **Evidence tie:** the setter scan in PR 2 names the machine, the path and the date it ran. The guard test ties to the PR head through the gate.
