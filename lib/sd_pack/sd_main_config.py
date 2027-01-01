"""`sd config`: a plugin's declared settings, read, set and unset (pack sd:11310)."""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys

import sd_lib
from sd_main_base import (
    CORE_SETTINGS,
    FIELD_PATTERN,
    PREFIX_PATTERN,
    RESERVED_PREFIXES,
    Refusal,
    UsageError,
)
from sd_main_manifest import validate_config, validate_kinds, validate_store
from sd_main_plugin import (
    SETTINGS_KEY,
    config_lock,
    recorded_prefixes,
    registry,
    scan,
    set_owners,
    setting_owners,
    settings,
    write_config,
)


def declared_config(prefix: str) -> tuple[dict[str, dict[str, str]], pathlib.Path]:
    """Read core declarations or a registered plugin manifest. Unknown prefixes refuse."""

    if prefix == "sd":
        return sd_lib.CORE_CONFIG, pathlib.Path(sd_lib.__file__)
    known = scan(registry(sd_lib.machine_config()), wanted=prefix)
    if prefix not in known:
        listed = ", ".join(sorted(known)) or "none"
        raise Refusal(f"no plugin registered under prefix {prefix!r} (registered: {listed})")
    manifest_path, manifest = known[prefix]
    declared = validate_config(manifest)
    if not declared:
        raise Refusal(f"{prefix} declares no `config` keys in {manifest_path}")
    return declared, manifest_path


def split_setting(dotted: str) -> tuple[str, str]:
    """`prefix.key` as its two halves, or a usage error.

    A usage error rather than a refusal: `sd config get google_account` with
    no prefix is a malformed invocation, not a request the command
    understood and declined.
    """

    prefix, separator, key = dotted.partition(".")
    if not separator or not prefix or not key:
        raise UsageError(f"{dotted!r} is not `<prefix>.<key>`")
    return prefix, key


def is_fleet(prefix: str, key: str) -> bool:
    """Whether `prefix.key` is a fleet key, held as a workflow database row (sd:3989).

    Every plugin key is one (sd:5109): non-secret configuration lives in the
    database. The `sd.*` keys outside `FLEET_KEYS` describe one machine -- its
    cores, its disks, its consent to send code out -- and stay in `config.json`.
    """
    return prefix != "sd" or key in sd_lib.FLEET_KEYS


def sourced_value(prefix: str, key: str, pattern: str | None = None) -> tuple[object, str]:
    """`prefix.key`'s value and its source: `database`, `file` or `default`.

    With a database a fleet key reads its row alone; a `config.json` line it
    leaves unread is named on stderr, so a stale line is seen, not read. A
    machine with no database reads the file.
    """
    if not is_fleet(prefix, key):
        value = settings(sd_lib.machine_config(), prefix).get(key)
        return value, "default" if value in (None, "") else "file"
    if prefix == "sd":
        value, source = sd_lib.fleet_setting(key)
    else:
        answered, value = sd_lib.database_setting(f"{prefix}.{key}")
        if not answered:
            value = settings(sd_lib.machine_config(), prefix).get(key)
            return value, "default" if value in (None, "") else "file"
        if value is not None and pattern is not None and not re.fullmatch(pattern, value):
            raise Refusal(f"{prefix}.{key} in the workflow database does not match {pattern!r}; set it again")
        source = "database"
    if source == "database" and key in settings(sd_lib.machine_config(), prefix):
        print(f"sd config: {prefix}.{key} in {sd_lib.machine_config_path()} is not read: the workflow database "
              f"answers for it; delete that line", file=sys.stderr)
    return value, source


def write_row(prefix: str, key: str, value: str | None, **shown: str | None) -> tuple[bool, str | None]:
    """Write a fleet key's row (`None` unsets): whether one was written, and the value it replaced.
    `before=` as `sd_lib.set_database_setting` takes it."""
    if prefix == "sd":
        return sd_lib.set_fleet_setting(key, value, None, **shown)
    return sd_lib.set_database_setting(f"{prefix}.{key}", value, None, **shown)


def config_get(args: argparse.Namespace) -> int:
    prefix, key = split_setting(args.key)
    declared, _ = declared_config(prefix)
    if key not in declared:
        raise Refusal(
            f"{prefix} declares no config key {key!r}"
            f" -- declared: {', '.join(sorted(declared))}")
    value = sourced_value(prefix, key, declared[key].get("pattern"))[0]
    if value in (None, ""):
        # The remedy matters more than the diagnosis, and this is inherited
        # rather than invented: the skills calling this are told to stop and
        # show the user exactly this output, so "is not set" alone leaves
        # somebody to go looking for the command that would fix it.
        raise Refusal(
            f"{args.key} is not set ({declared[key]['description']}). Run:\n"
            f"    sd config set {args.key} <value>")
    print(value)
    return 0


def config_set(args: argparse.Namespace) -> int:
    was, database = replace_setting(args.key, args.value)
    print(f"{args.key}: {was or '(unset)'} -> {args.value.strip()}{' (workflow database)' if database else ''}")
    return 0


def replace_setting(dotted: str, value: str, **shown: str | None) -> tuple[object, bool]:
    """`config set`, for the dashboard's process too (sd:15112): the value replaced, and whether a row was written.
    `before=`, the value its page showed, is checked with the row's write (sd:15942) or under the file's lock (sd:16666)."""
    prefix, key = split_setting(dotted)
    declared, manifest_path = declared_config(prefix)
    if key not in declared:
        raise Refusal(
            f"{prefix} declares no config key {key!r}"
            f" -- declared: {', '.join(sorted(declared))}")
    value = value.strip()
    if not value:
        raise Refusal(f"{dotted} cannot be set to an empty value; use `sd config unset`")
    pattern = declared[key].get("pattern")
    if pattern is not None and not re.fullmatch(pattern, value):
        # Anchored by `fullmatch` rather than by asking the manifest to write
        # `^...$`. A plugin author who forgets the anchors would otherwise
        # ship a pattern that accepts anything containing a match, which is
        # the permissive failure nobody notices.
        raise Refusal(f"{value!r} does not match {pattern!r} ({declared[key]['description']})")

    if is_fleet(prefix, key):
        # The row, never the file; a machine with no database keeps the file (sd:3989).
        written, replaced = write_row(prefix, key, value, **shown)
        if written:
            return replaced, True
        if key in ("hub_name", "status_companions", "notion_private_folder", "notion_team_folder",
                   "notion_experiments", "notion_experiment_tasks", "ticket_guard", "run_limit"):
            # The fence reads the row alone (sd:4044): a file value would show here and fence nothing.
            # Non-secret fleet configuration lives in the database, not a file (sd:5109); the publish
            # settings read the row, then their old variable, never this file (sd:5141).
            raise Refusal(f"{dotted} lives in the workflow database, and this machine has none; "
                          "set it on the hub or on a satellite")
    with config_lock():
        config_path = sd_lib.machine_config_path()
        config = sd_lib.machine_config(config_path)
        stored = config.get(SETTINGS_KEY)
        if stored is not None and not isinstance(stored, dict):
            raise Refusal(f"machine config `{SETTINGS_KEY}` is not an object")
        mine = dict(settings(config, prefix))
        was = mine.get(key)
        if "before" in shown and shown["before"] != (was if isinstance(was, str) else None):  # a page shows no other type
            from sd_db.writes import SettingStale  # noqa: PLC0415 - a machine with no database has no page to pass `before`
            raise SettingStale(f"{dotted} changed since it was read; read it again")
        mine[key] = value
        config[SETTINGS_KEY] = {**(stored or {}), prefix: mine}
        holder = next((r for r, p in recorded_prefixes(config).items() if p == prefix and r in registry(config)), None)
        if holder is not None:
            set_owners(config, prefix, {**setting_owners(config, prefix), key: holder})
        write_config(config, config_path)
    return was, False


def declarable(prefix: str, key: str) -> bool:
    """Whether a plugin's manifest could declare `prefix.key`, so no core row reads as a removed plugin's (sd:15986):
    a key holds no dot, which leaves out `policy.owner.<owner>` and `google.accounts.<realm>.email`."""
    return (PREFIX_PATTERN.fullmatch(prefix) is not None and FIELD_PATTERN.fullmatch(key) is not None
            and prefix not in RESERVED_PREFIXES and f"{prefix}.{key}" not in CORE_SETTINGS)


@config_lock()
def config_unset(args: argparse.Namespace) -> int:
    prefix, key = split_setting(args.key)
    if not args.shared or not declarable(prefix, key):  # `remove` keeps the shared rows, so no plugin may be left (sd:15986)
        declared_config(prefix)
    if args.shared:
        return unset_row(args.key, prefix, key)
    config_path = sd_lib.machine_config_path()
    config = sd_lib.machine_config(config_path)
    mine = dict(settings(config, prefix))
    # This machine's line goes first, the shared row only once none is left: a remove names this command for
    # the line it kept, and one run cleared another machine's row and kept the line (lane review of sd:13217).
    if not args.local and is_fleet(prefix, key) and key not in mine:
        # A cleared row, so a file value the row hid cannot come back (sd:3989).
        if sourced_value(prefix, key)[0] in (None, ""):
            raise Refusal(f"{args.key} is not set")
        written, _was = write_row(prefix, key, None)
        if written:
            print(f"unset {args.key} (workflow database)")
            return 0
    if key not in mine:
        raise Refusal(f"{args.key} is not set" + (" in this machine's config" if args.local else ""))
    # Read the row before the line goes: a failed read after it left a retry that cleared the row (sd:13217).
    shared = is_fleet(prefix, key) and sourced_value(prefix, key)[0] not in (None, "")
    mine.pop(key)
    set_owners(config, prefix, {k: v for k, v in setting_owners(config, prefix).items() if k != key})
    held = config.get(SETTINGS_KEY)
    stored = dict(held) if isinstance(held, dict) else {}
    # An emptied namespace is removed rather than left as `{}`. The config is
    # read by eye often enough that a residue of every plugin ever configured
    # is noise, and absence and emptiness already mean the same thing here.
    if mine:
        stored[prefix] = mine
    else:
        stored.pop(prefix, None)
    if stored:
        config[SETTINGS_KEY] = stored
    else:
        config.pop(SETTINGS_KEY, None)
    write_config(config, config_path)
    print(f"unset {args.key}")
    if shared:
        print(f"the workflow database still holds {args.key}, which every machine reads; "
              f"`sd config unset --shared {args.key}` unsets it")
    return 0


def unset_row(dotted: str, prefix: str, key: str) -> int:
    """`unset --shared`: the workflow database row alone, and this machine's line stays. A remove names one
    command per store, as a plain unset deletes the line first (lane review of sd:13217)."""
    if not is_fleet(prefix, key):
        raise Refusal(f"{dotted} is this machine's alone, in no shared row; unset it without --shared")
    value, source = sourced_value(prefix, key)
    if source != "database":
        raise Refusal(f"this machine has no workflow database, so no shared row holds {dotted}")
    if value in (None, ""):
        raise Refusal(f"{dotted} is not set in the workflow database")
    write_row(prefix, key, None)
    print(f"unset {dotted} (workflow database)")
    return 0


def config_values(prefix: str) -> dict[str, dict[str, object]]:
    """Every declared key of `prefix`, each its declaration with `value` and `source`: what `config list --json` prints."""
    declared, _ = declared_config(prefix)
    # Each key with its source, so a fleet key's row and an ignored file line are told apart (sd:3989).
    found = {key: sourced_value(prefix, key, declared[key].get("pattern")) for key in sorted(declared)}
    return {key: {**declared[key], "value": value, "source": source} for key, (value, source) in found.items()}


def config_list(args: argparse.Namespace) -> int:
    """Every declared key of one plugin, set or not, with what it is for.

    Unset keys are listed rather than skipped: the question this answers is
    "what can I configure", and a list of only what somebody already set
    cannot answer it.
    """

    declared = config_values(args.prefix)
    stored = settings(sd_lib.machine_config(), args.prefix)
    if args.json:
        json.dump(declared, sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
        return 0
    width = max(len(key) for key in declared)
    for key, spec in declared.items():
        print(f"{key:<{width}}  {spec['value'] or '(unset)'}  [{spec['source']}]")
        print(f"{'':<{width}}  {spec['description']}")
    unread = sorted(set(stored) - set(declared))
    if unread:
        # A key the manifest stopped declaring. Reported rather than deleted:
        # the plugin may be mid-rename, and this command does not get to
        # decide that a setting somebody wrote is rubbish.
        print(f"\nnot declared by {args.prefix} any more: {', '.join(unread)}")
    return 0


def resolve_kind(
        reference: object) -> tuple[dict[str, object], dict[str, object], str, pathlib.Path]:
    """`<prefix>.<kind>` -> that kind, its store block, the kind name, its checkout.

    The checkout comes back because `sections.template` is a path relative to
    it and 8-iv has to open that file; every other caller ignores it.

    Read from the manifest on disk at every invocation, never from the machine
    config: the registry holds a path and the manifest holds the truth, which
    is the same reason `sd plugin list` opens every manifest it lists.
    """

    if not isinstance(reference, str) or reference.count(".") != 1:
        raise UsageError(f"{reference!r} is not a <prefix>.<kind> reference")
    prefix, name = reference.split(".")
    owner = scan(registry(sd_lib.machine_config()), wanted=prefix).get(prefix)
    if owner is None:
        raise Refusal(f"no registered plugin has prefix {prefix!r}")
    manifest_path, manifest = owner
    kinds = validate_kinds(manifest, manifest_path.parent)
    if name not in kinds:
        raise Refusal(
            f"plugin {prefix!r} declares no kind {name!r}"
            f" (it declares {', '.join(sorted(kinds)) or 'none'})")
    store = validate_store(manifest, kinds)
    if store is None:
        raise Refusal(f"plugin {prefix!r} declares no `store`, so {reference} is not kept")
    kind = kinds[name]
    assert isinstance(kind, dict)  # validate_kind builds it; narrows for the type checker
    return kind, store, name, manifest_path.parent


def store_fields(kind: dict[str, object]) -> list[str]:
    declared = kind["fields"]
    assert isinstance(declared, list)  # validate_kind builds it; narrows for the type checker
    return [str(field) for field in declared]


def status_filter(kind: dict[str, object], wanted: str | None) -> str | None:
    """`--status`, refused when the kind has no `status` field to filter on.

    Without this the flag silently matches nothing, which reads as "no notes in
    that status" rather than "this kind has no statuses" -- the vacuous-check
    failure this rollout keeps finding, in the shape of a filter instead of a
    gate.
    """

    if wanted is None:
        return None
    if "status" not in store_fields(kind):
        raise Refusal("this kind declares no `status` field, so --status cannot select anything")
    return wanted
