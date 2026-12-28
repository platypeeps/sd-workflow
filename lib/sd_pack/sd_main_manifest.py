"""`sd plugin add`'s manifest reader: each key's check, generic over kinds (pack sd:11310)."""

from __future__ import annotations

import json
import os
import pathlib
import re

import sd_lib
from sd_main_base import (
    DRIVERS,
    FIELD_PATTERN,
    INTERFACE,
    INTERFACE_OLDEST,
    KIND_KEYS,
    KIND_REQUIRED,
    MANIFEST_NAME,
    NAME_PATTERN,
    PREFIX_PATTERN,
    REMOVED_DRIVERS,
    REPO_PATTERN,
    RESERVED_PREFIXES,
    RETIRED_STORE_KEYS,
    STORE_KEYS,
    TAB_PATTERN,
    Refusal,
)


def read_manifest(path: pathlib.Path) -> dict[str, object]:
    """The manifest at `path`, whole. Shape errors refuse; absence refuses."""

    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise Refusal(f"no {MANIFEST_NAME} at {path}") from None
    except (OSError, UnicodeDecodeError) as error:
        raise Refusal(f"cannot read {path}: {error}") from None
    try:
        loaded = json.loads(text)
    except json.JSONDecodeError as error:
        raise Refusal(f"{path} is not valid JSON: {error}") from None
    if not isinstance(loaded, dict):
        raise Refusal(f"{path} holds a {type(loaded).__name__}, not a JSON object")
    return loaded


#: Every key `sd` reads out of a manifest. Each one is a `manifest.get()` call
#: site in this file, and `validate_manifest_keys` is what keeps the two lists
#: the same: a key added to one without the other either refuses a manifest
#: that works or accepts one nothing reads. `workflow` is the ninth, by the
#: decision recorded on sd:1425; `skills` and `agents` the tenth and eleventh
#: (sd:15129), `bin` the twelfth (sd:15130), `description` the thirteenth (sd:15418), `name` the fourteenth and `channels` the fifteenth (sd:15772).
MANIFEST_KEYS = frozenset(
    {"prefix", "interface", "kinds", "store", "config", "issues", "dashboard", "vendor",
     "workflow", "skills", "agents", "bin", "description", "name", "channels"}
)

#: Where a message about a version sends its reader.
INTERFACE_GUIDE = "docs/plugins.md, Interface versions"


def validate_interface(manifest: dict[str, object]) -> str:
    """`interface`: the plugin interface this plugin was written for (sd:15848), judged against what this pack serves.

    A warning for an older one still served, "" for the current one, a refusal for any other. A manifest that names
    none reads as 1: every plugin written before the key had a meaning. Run it before `validate_manifest_keys`, so a
    newer plugin with a newer key hears "update the pack" and not "unknown key".
    """

    value = manifest.get("interface", 1)
    if type(value) is not int or value < 1:  # `true` is an int to isinstance
        raise Refusal(f"`interface` is {json.dumps(value)[:40]}; write the version as a whole number of 1 or more, "
                      f"such as {INTERFACE}")
    unnamed = "" if "interface" in manifest else " (the manifest names no `interface`, so it reads as 1)"
    if value > INTERFACE:
        raise Refusal(f"the plugin is written for interface {value} and this pack is at interface {INTERFACE}. Update "
                      f"the pack, or pin an older plugin commit with `sd plugin update NAME --commit SHA`")
    if value < INTERFACE_OLDEST:
        raise Refusal(f"the plugin is written for interface {value}{unnamed} and this pack serves {INTERFACE_OLDEST} to "
                      f"{INTERFACE}. Update the plugin: see {INTERFACE_GUIDE}")
    if value < INTERFACE:
        return (f"the plugin is written for interface {value}{unnamed} and this pack is at interface {INTERFACE}, "
                f"which still serves it: see {INTERFACE_GUIDE}")
    return ""


#: The most characters a plugin's `description` may hold: one or two plain sentences (sd:15418).
DESCRIPTION_LIMIT = 300


def validate_description(manifest: dict[str, object]) -> str | None:
    """`description`: what the plugin adds and who it is for, shown by `sd plugin list` and Settings (sd:15418).

    Optional, so an older manifest still loads; one present is a non-empty
    line of at most DESCRIPTION_LIMIT characters, with no line break or other
    control character, as Settings draws it on one row.
    """

    value = manifest.get("description")
    if value is None:
        return None
    if not isinstance(value, str):
        raise Refusal(f"`description` is a {type(value).__name__}, not a string")
    if not value.strip():
        raise Refusal("`description` is empty; leave it out instead")
    if len(value) > DESCRIPTION_LIMIT:
        raise Refusal(f"`description` is {len(value)} characters, longer than {DESCRIPTION_LIMIT}")
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise Refusal("`description` holds a line break or control character; write it as one line")
    return value.strip()


#: The most characters a plugin's `name` may hold: one line of a list (sd:15772).
NAME_LIMIT = 40


def validate_name(manifest: dict[str, object]) -> str | None:
    """`name`: what the plugin is called where it is listed, in place of its prefix (sd:15772).

    Optional, so an older manifest still loads; one present is a non-empty line of at most NAME_LIMIT characters with
    no control character.
    """

    value = manifest.get("name")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise Refusal("`name` is not a non-empty string; leave it out instead")
    if len(value) > NAME_LIMIT or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise Refusal(f"`name` is longer than {NAME_LIMIT} characters or holds a control character")
    return value.strip()


#: What a channel's `send` may hold in place of the message: the core puts the title and the body there.
CHANNEL_PLACEHOLDERS = ("{title}", "{body}")


def _channel(channel: object, seen: list[dict[str, object]]) -> dict[str, object]:
    """One entry of `channels` as `validate_channels` keeps it, or the refusal that names what is wrong with it."""

    if not isinstance(channel, dict) or set(channel) - {"id", "label", "send"}:
        raise Refusal("`channels` holds something that is not an object of id, label and send")
    name, label, send = channel.get("id"), channel.get("label"), channel.get("send")
    if not isinstance(name, str) or not TAB_PATTERN.fullmatch(name):
        raise Refusal(f"channel id {name!r} is not {TAB_PATTERN.pattern}")
    if any(before["id"] == name for before in seen):
        raise Refusal(f"channel id {name!r} is declared twice")
    if not isinstance(label, str) or not label.strip():
        raise Refusal(f"channel {name!r} declares no `label`")
    if (not isinstance(send, list) or not send or not all(isinstance(part, str) and part for part in send)
            or send[0].startswith("-") or any(mark in send[0] for mark in CHANNEL_PLACEHOLDERS)):
        raise Refusal(f"channel {name!r}: `send` is a list of arguments, the program first and the message not in it")
    return {"id": name, "label": label.strip(), "send": list(send)}


def validate_channels(manifest: dict[str, object]) -> list[dict[str, object]]:
    """`channels`: the ways this plugin delivers one message to the operator (sd:15772), each `{id, label, send}`.

    `send` is the command as a list of arguments, run without a shell from the plugin's folder: `{title}` and `{body}`
    in an argument are replaced by the message, and the first argument, the program, holds neither.
    `sd_notify.notify_operator` hands every message to every channel and records what each said.
    """

    declared = manifest.get("channels")
    if declared is None:
        return []
    if not isinstance(declared, list) or not declared:
        raise Refusal("`channels` is not a non-empty list")
    seen: list[dict[str, object]] = []
    for channel in declared:
        seen.append(_channel(channel, seen))
    return seen


def validate_manifest_keys(manifest: dict[str, object]) -> None:
    """Refuse a top-level key outside the closed vocabulary (R11-D14).

    Every other block in this file refuses a key its table does not name. The
    top level did not, and it is the one place where being ignored is silent
    rather than loud: a misspelled *block* is not a malformed block, it is an
    absent one. `add` runs one validator per key it knows, so `"configg"`
    registered clean and `validate_config` returned `{}` -- a plugin that
    declares nothing, and a `sd config get <prefix>.<key>` that refuses months
    later with `declares no config keys`, after a manifest edit nothing
    read back.

    This does not live in `read_manifest`. Two of its callers answer a refusal
    with `continue`, so checking there would drop the whole plugin out of the
    registry rather than name the typo -- the same silence one layer further
    down.
    """

    unknown = sorted(set(manifest) - MANIFEST_KEYS)
    if unknown:
        raise Refusal(
            f"manifest carries key(s) outside the closed vocabulary: "
            f"{', '.join(unknown)} (the vocabulary is {', '.join(sorted(MANIFEST_KEYS))})"
        )


def validate_prefix(manifest: dict[str, object], *, known: dict[str, pathlib.Path]) -> str:
    """The manifest's `prefix`, or a refusal naming why it cannot be used."""

    value = manifest.get("prefix")
    if not isinstance(value, str) or not value:
        raise Refusal(f"manifest declares no `prefix` (needs {PREFIX_PATTERN.pattern})")
    if not PREFIX_PATTERN.fullmatch(value):
        raise Refusal(f"prefix {value!r} is not two to eight lowercase letters")
    if value in RESERVED_PREFIXES:
        # This is also the whole of the command-collision check. Every backbone
        # command is spelled `sd-*`, so a `<prefix>-*` surface can shadow one
        # only when the prefix is `sd` itself -- which this refuses. Enumerating
        # the eight commands here would look like a stronger guarantee while
        # testing the same single condition.
        raise Refusal(f"prefix {value!r} is reserved by the backbone")
    if value in known:
        raise Refusal(f"prefix {value!r} is already registered by {known[value].parent}")
    return value


def validate_pages(manifest: dict[str, object], root: pathlib.Path) -> pathlib.Path | None:
    """`dashboard.pages`: the folder of page modules the dashboard loads (sd:12087).

    A relative folder inside the plugin, checked by the same rule as every
    other manifest path. The modules there define `PAGE`, as the core pages
    do; the dashboard reads the folder from `sd plugin list --json` at start.
    `tile` and `tabs` are gone: nothing read them once their loader was.
    `actions` is gone too: the manifest declared commands that nothing ran.
    """

    dashboard = manifest.get("dashboard")
    if dashboard is None:
        return None
    if not isinstance(dashboard, dict):
        raise Refusal("`dashboard` is not an object")
    if "actions" in dashboard:
        raise Refusal("`dashboard.actions` is gone: nothing ran an action. A page's own route does the work now: "
                      "`Page.api`, or `Page.actions` for one the dashboard runs")
    unknown = sorted(set(dashboard) - {"pages"})
    if unknown:
        raise Refusal(f"`dashboard` carries unknown key(s): {', '.join(unknown)}")
    if "pages" not in dashboard:
        return None
    folder = inside(root, dashboard["pages"], "`dashboard.pages`")
    if not folder.is_dir():
        raise Refusal(f"`dashboard.pages` {dashboard['pages']!r} is not a folder")
    return folder


def inside(root: pathlib.Path, value: object, what: str,
           *, regular_file: bool = False) -> pathlib.Path:
    """`value` as a path under `root`, or a refusal saying why it is not.

    Three ways out of a checkout are closed rather than one, because each is a
    different mistake and only the first is the one people think of: an
    absolute path, a `..` segment, and a symlink that lands outside after
    resolution. The last is the one a `..` check misses entirely -- a manifest
    may name `vendor/upstream`, and `vendor/upstream` may be a link to
    somewhere else on the machine.

    A path that does not exist refuses too. Registration is the one moment
    somebody is looking, and a template or vendored tree that is missing
    becomes a failure at use time in a command that has no idea why.
    """

    if not isinstance(value, str) or not value.strip():
        raise Refusal(f"{what} is not a non-empty path")
    relative = pathlib.PurePosixPath(value)
    if relative.is_absolute() or ".." in relative.parts:
        raise Refusal(f"{what} {value!r} must be a relative path inside the plugin")
    try:
        resolved = (root / value).resolve()
    except (OSError, ValueError, RuntimeError) as error:
        # Three classes, because `resolve()` picks a different one per version
        # and per fault, and a manifest that names a bad path must refuse in
        # every combination rather than print a stack trace at the person
        # holding it. A symlink loop raises `RuntimeError("Symlink loop from
        # ...")` on 3.10-3.12 and quietly returns the link itself on 3.9 and
        # 3.13+; a NUL byte, which JSON can write as an escape and no
        # filesystem can hold, raises `ValueError` on 3.9 and 3.14 alike.
        #
        # Found by CI, not by the probe that preceded it: that probe ran 3.9.6
        # and 3.14.7 -- the two ends -- and the behaviour that crashes lives in
        # the middle, on the interpreter the pull request was already testing
        # against. Sampling the extremes is not sampling the range.
        raise Refusal(f"{what} {value!r} is not a usable path: {error}") from error
    if resolved != root.resolve() and root.resolve() not in resolved.parents:
        raise Refusal(f"{what} {value!r} resolves outside the plugin checkout")
    if not resolved.exists():
        raise Refusal(f"{what} {value!r} does not exist")
    if regular_file and not resolved.is_file():
        # Existence alone is not the check a template needs. A directory at
        # `templates/tip.md` satisfies "it is there" and fails the moment
        # somebody renders a note, which is the deferral registration exists
        # to prevent. A vendored `path` takes either, because a vendored tree
        # is the ordinary case.
        raise Refusal(f"{what} {value!r} is not a regular file")
    return resolved


def name_list(value: object, what: str, *, within: frozenset[str] | None = None) -> list[str]:
    """A non-empty list of unique names, optionally drawn from `within`.

    The `within` check is the one that earns its place. A `protected-fields`
    naming a field the kind does not declare protects nothing, and reads in
    every review as though it protects something -- the same vacuous-check
    failure this rollout keeps finding in its own gates.

    The running tally that used to sit in this sentence is gone on purpose. It
    said three here and four in the journal entry describing the same incident,
    and neither number could be checked against anything -- a count nobody can
    verify is the vacuous form of the very failure it was counting.
    """

    if not isinstance(value, list) or not value:
        raise Refusal(f"{what} is not a non-empty list")
    seen: list[str] = []
    for entry in value:
        if not isinstance(entry, str) or not FIELD_PATTERN.fullmatch(entry):
            raise Refusal(f"{what} holds {entry!r}, which is not {FIELD_PATTERN.pattern}")
        if entry in seen:
            raise Refusal(f"{what} names {entry!r} twice")
        if within is not None and entry not in within:
            raise Refusal(f"{what} names {entry!r}, which is not one of the kind's `fields`")
        seen.append(entry)
    return seen


def validate_transitions(value: object, what: str) -> set[str]:
    """`transitions` as a status graph, returning every status it mentions.

    The status set is the return value rather than the graph, because it is
    what the other keys are checked against: an `initial-status` or a
    `human-only` target that names a status no transition mentions is a status
    nothing can ever leave or reach, and the manifest is where that is cheap
    to see.
    """

    if not isinstance(value, dict) or not value:
        raise Refusal(f"{what} is not a non-empty object")
    statuses: set[str] = set()
    for source, targets in value.items():
        if not isinstance(source, str) or not NAME_PATTERN.fullmatch(source):
            raise Refusal(f"{what} holds status {source!r}, which is not {NAME_PATTERN.pattern}")
        if not isinstance(targets, list) or not targets:
            raise Refusal(f"{what}[{source!r}] is not a non-empty list of statuses")
        seen: list[str] = []
        for target in targets:
            if not isinstance(target, str) or not NAME_PATTERN.fullmatch(target):
                raise Refusal(
                    f"{what}[{source!r}] holds {target!r}, which is not {NAME_PATTERN.pattern}")
            if target in seen:
                raise Refusal(f"{what}[{source!r}] names {target!r} twice")
            if target == source:
                # Not pedantry: a self-transition is how a caller asks the
                # store to "move" an item and have nothing happen, which is a
                # no-op that reads in a log as a state change.
                raise Refusal(f"{what}[{source!r}] transitions to itself")
            seen.append(target)
        statuses.add(source)
        statuses.update(seen)
    return statuses


def validate_sections(value: object, root: pathlib.Path, what: str) -> dict[str, object]:
    """`sections`: the ordered H2 list, and the template that renders them.

    Both halves, because r5 wrote this key as "ordered H2 list plus the
    template path in the plugin repo" and either alone is unusable -- an order
    with no template renders nothing, a template with no order is a body
    whose shape no reader can check.

    Section titles are free text rather than `NAME_PATTERN`: they are headings
    a person reads (`## Score`, `## Drive docs`), and constraining them to
    lowercase-hyphen would be the backbone deciding how a plugin's notes are
    written.
    """

    if not isinstance(value, dict):
        raise Refusal(f"{what} is not an object")
    order = value.get("order")
    if not isinstance(order, list) or not order:
        raise Refusal(f"{what}.order is not a non-empty list")
    seen: list[str] = []
    for title in order:
        if not isinstance(title, str) or not title.strip():
            raise Refusal(f"{what}.order holds {title!r}, which is not a non-empty heading")
        if title in seen:
            raise Refusal(f"{what}.order names {title!r} twice")
        seen.append(title)
    template = value.get("template")
    if template is None:
        raise Refusal(f"{what} declares no `template`")
    inside(root, template, f"{what}.template", regular_file=True)
    unknown = sorted(set(value) - {"order", "template"})
    if unknown:
        raise Refusal(f"{what} carries unknown key(s): {', '.join(unknown)}")
    return {"order": seen, "template": str(template)}


def validate_floor(value: object, fields: frozenset[str], what: str) -> dict[str, float]:
    """`floor`: field -> numeric minimum.

    Field-keyed rather than a bare number, because a bare number cannot say
    what it bounds. The one floor that exists in the fleet today is
    `pack.py`'s `SCORE_FLOOR = 6` on the `score` field, and the backbone must
    be able to enforce it without knowing that `score` means anything.

    `bool` is excluded explicitly: `isinstance(True, int)` is true in Python,
    so `"floor": {"score": true}` would otherwise register as a minimum of 1.
    """

    if not isinstance(value, dict) or not value:
        raise Refusal(f"{what} is not a non-empty object")
    floors: dict[str, float] = {}
    for field, minimum in value.items():
        if not isinstance(field, str) or field not in fields:
            raise Refusal(f"{what} floors {field!r}, which is not one of the kind's `fields`")
        if isinstance(minimum, bool) or not isinstance(minimum, (int, float)):
            raise Refusal(f"{what}[{field!r}] is {minimum!r}, which is not a number")
        floors[field] = minimum
    return floors


def validate_kind(name: str, kind: object, root: pathlib.Path) -> dict[str, object]:
    """One `kinds.<name>` entry, checked for shape and internal consistency."""

    what = f"kinds[{name!r}]"
    if not isinstance(kind, dict):
        raise Refusal(f"{what} is not an object")
    unknown = sorted(set(kind) - KIND_KEYS)
    if unknown:
        raise Refusal(
            f"{what} carries key(s) outside the closed vocabulary: {', '.join(unknown)}"
            f" (the eight are {', '.join(sorted(KIND_KEYS))})")
    missing = [key for key in KIND_REQUIRED if key not in kind]
    if missing:
        raise Refusal(f"{what} declares no {', '.join(repr(key) for key in missing)}")

    # Declaration order is kept, not sorted. It is the column order `sd store
    # list` prints, and the manifest is where the plugin says which field
    # matters most -- `pack.py` printed status, score, rating in that order and
    # not alphabetically. `name_list` already refuses duplicates, so keeping
    # the order costs nothing and sorting discards information no other key
    # carries.
    declared = name_list(kind["fields"], f"{what}.fields")
    fields = frozenset(declared)
    checked: dict[str, object] = {"fields": declared}

    if "transitions" in kind:
        # A status graph on a kind with no `status` field governs nothing: no
        # note can hold the value the graph is about, and 8-iv would have
        # nowhere to write a transition it just allowed. `status_filter`
        # already refuses `--status` on such a kind from the read side; this is
        # the same gap closed on the declaration side. `initial-status` is
        # deliberately NOT included: it is required of every kind, so requiring
        # a `status` field for it would make a statusless kind unregisterable
        # and `status_filter`'s refusal unreachable.
        if "status" not in fields:
            raise Refusal(
                f"{what}.transitions needs a `status` field to act on,"
                f" and the kind declares {', '.join(declared)}")
        statuses = validate_transitions(kind["transitions"], f"{what}.transitions")
        checked["transitions"] = kind["transitions"]
    else:
        statuses = None

    initial = kind["initial-status"]
    if not isinstance(initial, str) or not NAME_PATTERN.fullmatch(initial):
        raise Refusal(f"{what}.initial-status is {initial!r}, not {NAME_PATTERN.pattern}")
    if statuses is not None and initial not in statuses:
        raise Refusal(
            f"{what}.initial-status is {initial!r}, which no transition mentions")
    checked["initial-status"] = initial

    for key in ("protected-fields", "unique-fields"):
        if key in kind:
            checked[key] = name_list(kind[key], f"{what}.{key}", within=fields)

    if "human-only" in kind:
        if "status" not in fields:
            raise Refusal(
                f"{what}.human-only reserves statuses, but the kind declares no `status` field"
                f" (it declares {', '.join(declared)})")
        actions = kind["human-only"]
        if not isinstance(actions, dict) or not actions:
            raise Refusal(f"{what}.human-only is not a non-empty object")
        for action, status in actions.items():
            if not isinstance(action, str) or not NAME_PATTERN.fullmatch(action):
                raise Refusal(
                    f"{what}.human-only holds action {action!r}, not {NAME_PATTERN.pattern}")
            if not isinstance(status, str) or not NAME_PATTERN.fullmatch(status):
                raise Refusal(
                    f"{what}.human-only[{action!r}] is {status!r}, not {NAME_PATTERN.pattern}")
            if statuses is not None and status not in statuses:
                raise Refusal(
                    f"{what}.human-only[{action!r}] is {status!r},"
                    " which no transition mentions")
        checked["human-only"] = actions

    if "floor" in kind:
        checked["floor"] = validate_floor(kind["floor"], fields, f"{what}.floor")
    if "sections" in kind:
        checked["sections"] = validate_sections(kind["sections"], root, f"{what}.sections")
    return checked


def validate_kinds(manifest: dict[str, object], root: pathlib.Path) -> dict[str, object]:
    """`kinds`, when declared. Absent is not an error; empty is."""

    kinds = manifest.get("kinds")
    if kinds is None:
        return {}
    if not isinstance(kinds, dict) or not kinds:
        # Empty is refused rather than treated as absent: a block that
        # declares nothing is a block somebody meant to fill, and silence
        # here is a store with no kinds discovered as a puzzle much later.
        raise Refusal("`kinds` is not a non-empty object")
    checked: dict[str, object] = {}
    for name, kind in kinds.items():
        if not isinstance(name, str) or not NAME_PATTERN.fullmatch(name):
            raise Refusal(f"kind name {name!r} is not {NAME_PATTERN.pattern}")
        checked[name] = validate_kind(name, kind, root)
    return checked


def validate_config(manifest: dict[str, object]) -> dict[str, dict[str, str]]:
    """`config.*`: the settings this plugin will accept, declared up front.

    Declared rather than free-form, because the surface this replaces already
    refused an unknown key. `pack.py config set` carried a closed
    `CONFIG_KEYS` map with a sentence of help per key, and step 10 deletes it;
    a generic key-value store would have quietly turned a typo into a setting
    nothing reads, which is a strictly worse surface than the one being
    removed. The description is required for the same reason it existed there:
    `config list` prints it, and the skills that call this are told to show
    the user its output rather than paraphrase it.

    `pattern` is optional and, when present, must compile **here**. A regex
    that only fails the first time somebody sets a value is a manifest that
    registered clean and is broken anyway.

    What this deliberately cannot express is a rule spanning two keys --
    the writing plugin's "the publishing folder and the writing folder must differ", where
    which folder a document sits in is the only thing saying whether it
    cleared the gates. That is business logic and it stays with the plugin.
    Encoding it here would mean the backbone learning what a Drive folder is.
    """

    config = manifest.get("config")
    if config is None:
        return {}
    if not isinstance(config, dict) or not config:
        raise Refusal("`config` is not a non-empty object")
    declared: dict[str, dict[str, str]] = {}
    for key, spec in config.items():
        if not isinstance(key, str) or not FIELD_PATTERN.fullmatch(key):
            raise Refusal(f"config key {key!r} is not {FIELD_PATTERN.pattern}")
        if not isinstance(spec, dict):
            raise Refusal(f"config[{key!r}] is not an object")
        description = spec.get("description")
        if not isinstance(description, str) or not description.strip():
            raise Refusal(f"config[{key!r}] declares no `description`")
        entry = {"description": description}
        pattern = spec.get("pattern")
        if pattern is not None:
            if not isinstance(pattern, str) or not pattern:
                raise Refusal(f"config[{key!r}].pattern is not a non-empty string")
            try:
                re.compile(pattern)
            except re.error as error:
                raise Refusal(f"config[{key!r}].pattern does not compile: {error}") from None
            entry["pattern"] = pattern
        unknown = sorted(set(spec) - {"description", "pattern"})
        if unknown:
            raise Refusal(f"config[{key!r}] carries unknown key(s): {', '.join(unknown)}")
        declared[key] = entry
    return declared


def validate_issues(manifest: dict[str, object]) -> str | None:
    """`issues.repo`: where this plugin's issues live, when it says."""

    issues = manifest.get("issues")
    if issues is None:
        return None
    if not isinstance(issues, dict):
        raise Refusal("`issues` is not an object")
    repo = issues.get("repo")
    if repo is None:
        raise Refusal("`issues` declares no `repo`")
    if not isinstance(repo, str) or not REPO_PATTERN.fullmatch(repo):
        raise Refusal(f"`issues.repo` is {repo!r}, which is not owner/name")
    unknown = sorted(set(issues) - {"repo"})
    if unknown:
        raise Refusal(f"`issues` carries unknown key(s): {', '.join(unknown)}")
    return repo


def validate_vendor(manifest: dict[str, object], root: pathlib.Path) -> dict[str, dict[str, str]]:
    """`vendor.*`: upstream content this plugin carries a copy of.

    Each entry names where the copy came from and where it lives, and both are
    required: a `source` with no `path` pins nothing, and a `path` with no
    `source` is a directory nobody can trace back. `sd plugin lock` hashes
    exactly what is declared here.
    """

    vendor = manifest.get("vendor")
    if vendor is None:
        return {}
    if not isinstance(vendor, dict) or not vendor:
        raise Refusal("`vendor` is not a non-empty object")
    checked: dict[str, dict[str, str]] = {}
    for name, entry in vendor.items():
        if not isinstance(name, str) or not NAME_PATTERN.fullmatch(name):
            raise Refusal(f"vendor name {name!r} is not {NAME_PATTERN.pattern}")
        if not isinstance(entry, dict):
            raise Refusal(f"vendor[{name!r}] is not an object")
        source = entry.get("source")
        if not isinstance(source, str) or not source.strip():
            raise Refusal(f"vendor[{name!r}] declares no `source`")
        inside(root, entry.get("path"), f"vendor[{name!r}].path")
        unknown = sorted(set(entry) - {"source", "path"})
        if unknown:
            raise Refusal(f"vendor[{name!r}] carries unknown key(s): {', '.join(unknown)}")
        checked[name] = {"source": source, "path": str(entry["path"])}
    return checked


#: Each payload key's file inside the plugin, by name: what `bin/sd_install.py` copies (sd:15129).
PAYLOAD_FILES = {"skills": "skills/{}/SKILL.md", "agents": "agents/{}.md", "bin": "bin/{}"}


def validate_payload(manifest: dict[str, object], root: pathlib.Path) -> dict[str, list[str]]:
    """`skills`, `agents` and `bin`: names whose files `sd_install.py --user` copies into ~/.claude beside the
    pack's, or links onto PATH beside its commands (sd:15130).

    Each name is a path segment there, so it answers to NAME_PATTERN, and its
    file must sit inside the plugin now: a listed skill nobody shipped is a
    skill that installs nowhere, and a command must be executable.
    """

    found: dict[str, list[str]] = {}
    for key, value in (("skills", manifest.get("skills")), ("agents", manifest.get("agents")),
                       ("bin", manifest.get("bin"))):
        # Only a key left out lists nothing: the installer prunes on that, so a null refuses.
        if key not in manifest:
            continue
        names = name_list(value, f"`{key}`")
        for name in names:
            if not NAME_PATTERN.fullmatch(name):
                raise Refusal(f"`{key}` holds {name!r}, which is not {NAME_PATTERN.pattern}")
            path = inside(root, PAYLOAD_FILES[key].format(name), f"{key}[{name!r}]", regular_file=True)
            if key == "bin" and not os.access(path, os.X_OK):
                raise Refusal(f"bin[{name!r}] is not executable")
        found[key] = names
    return found


def validate_store(manifest: dict[str, object], kinds: dict[str, object], *,
                   registering: bool = False) -> dict[str, object] | None:
    """`store`: which driver holds this plugin's kinds.

    The `db` driver keeps every kind as rows and nothing else, so the block is
    `{"driver": "db"}`. A `root` or `bases` left from the vault mirror refuses
    by name with that form at `plugin add` (sd:11254). Every read path ignores
    them: a manifest registered before the upgrade keeps its store working.
    """

    store = manifest.get("store")
    if store is None:
        return None
    if not isinstance(store, dict):
        raise Refusal("`store` is not an object")
    retired = sorted(set(store) & RETIRED_STORE_KEYS)
    if retired and not registering:
        store = {key: value for key, value in store.items() if key not in RETIRED_STORE_KEYS}
    elif retired:
        raise Refusal(
            f"`store` carries {', '.join(repr(key) for key in retired)}, which the `db` driver "
            f"no longer takes: rows are the only home (sd:11254). Write `\"store\": "
            f"{{\"driver\": \"db\"}}`")
    unknown = sorted(set(store) - STORE_KEYS)
    if unknown:
        raise Refusal(f"`store` carries unknown key(s): {', '.join(unknown)}")
    if "driver" not in store:
        raise Refusal("`store` declares no 'driver'")
    if not kinds:
        raise Refusal("`store` is declared but the manifest declares no `kinds` to keep")

    driver = store["driver"]
    if not isinstance(driver, str):
        raise Refusal(f"`store.driver` is not a string: {driver!r}; write \"db\"")
    if driver in REMOVED_DRIVERS:
        raise Refusal(
            f"`store.driver` is {driver!r}, which was removed (sd:4627): rows are the source now. "
            f"Set `store.driver` to \"db\"; the plugin's notes must already be rows (an earlier "
            f"pack's `sd db import {driver}` makes them)")
    if driver not in DRIVERS:
        raise Refusal(
            f"`store.driver` is {driver!r}; the driver(s) are {', '.join(sorted(DRIVERS))}")
    return {"driver": driver}


def validate_workflow_status(value: object, kind: dict[str, object], what: str) -> dict[str, str]:
    """`workflow.<kind>.status`: every ladder word mapped to one of `ROW_STATUSES`.

    The ladder is `initial-status` plus every word `transitions` names, the
    same set `validate_transitions` returns. Coverage is checked both ways: a
    word the map misses is a note the import refuses, and a word the ladder
    cannot hold is a mapping nothing ever reads.
    """

    if not isinstance(value, dict) or not value:
        raise Refusal(f"{what} is not a non-empty object")
    initial = kind["initial-status"]
    transitions = kind.get("transitions", {})
    assert isinstance(initial, str) and isinstance(transitions, dict)  # validate_kind checks both
    ladder: set[str] = {initial}
    for source, targets in transitions.items():
        assert isinstance(targets, list)  # validate_transitions checks it
        ladder.update([source, *targets])
    missing = sorted(ladder - set(value))
    if missing:
        raise Refusal(f"{what} maps no status for ladder word(s): {', '.join(missing)}")
    for word, status in value.items():
        if word not in ladder:
            raise Refusal(f"{what} maps {word!r}, which the kind's ladder cannot hold")
        if status not in sd_lib.ROW_STATUSES:
            raise Refusal(f"{what} maps {word!r} to {status!r}, not one of {', '.join(sd_lib.ROW_STATUSES)}")
    return dict(value)


def refuse_db_kinds(kinds: dict[str, object], workflow: object) -> None:
    """What the `db` store driver needs of each kind: the status is the row's stage.

    So a kind kept in rows needs a `workflow` map, which names the row status
    of each stage, and `unique-fields` cannot name `status`, which no
    uniqueness check reads there.
    """

    for name in sorted(set(kinds) - set(workflow if isinstance(workflow, dict) else {})):
        raise Refusal(f"kind {name!r} has no `workflow` map, and the `db` store driver keeps "
                      f"its rows' status by that map")
    for name, kind in sorted(kinds.items()):
        assert isinstance(kind, dict)  # validate_kinds builds it
        if "status" in (kind.get("unique-fields") or []):
            raise Refusal(f"kind {name!r}: under the `db` store driver the status is the row's "
                          f"stage, so `unique-fields` cannot name `status`")


def validate_workflow(manifest: dict[str, object], kinds: dict[str, object],
                      store: dict[str, object] | None) -> dict[str, dict[str, object]]:
    """`workflow`: the kinds kept as rows, each ladder word mapped to a row status (sd:1098).

    A top-level block rather than a ninth `kinds.*` key, for the reason
    `store` is one: whether a kind becomes a row is a fact about the
    backbone's database, not about the note. Each kind may name the field
    that holds its due date.
    """

    workflow = manifest.get("workflow")
    if workflow is None:
        if store is not None:
            refuse_db_kinds(kinds, workflow)
        return {}
    if not isinstance(workflow, dict) or not workflow:
        raise Refusal("`workflow` is not a non-empty object")
    if store is None:
        raise Refusal("`workflow` keeps kinds as rows, so the manifest needs "
                      "`\"store\": {\"driver\": \"db\"}`")
    checked: dict[str, dict[str, object]] = {}
    for name, entry in workflow.items():
        what = f"`workflow[{name!r}]`"
        if name not in kinds:
            raise Refusal(f"`workflow` names {name!r}, which is not a declared kind")
        if not isinstance(entry, dict):
            raise Refusal(f"{what} is not an object")
        unknown = sorted(set(entry) - {"status", "due-field"})
        if unknown:
            raise Refusal(f"{what} carries unknown key(s): {', '.join(unknown)}")
        kind = kinds[name]
        assert isinstance(kind, dict)  # validate_kinds builds it
        status = validate_workflow_status(entry.get("status"), kind, f"`workflow[{name!r}].status`")
        checked[name] = {"status": status}
        if "due-field" in entry:
            due = entry["due-field"]
            fields = kind["fields"]
            assert isinstance(fields, list)  # validate_kind builds it
            if due not in fields:
                raise Refusal(f"`workflow[{name!r}].due-field` is {due!r}, "
                              f"which is not one of the kind's `fields`")
            checked[name]["due-field"] = due
    if store is not None:
        refuse_db_kinds(kinds, checked)
    return checked
