"""`sd store`: add, import, set, list and get over a kind's rows (pack sd:11310)."""

from __future__ import annotations

import argparse
import contextlib
import getpass
import json
import os
import pathlib
import re
import sqlite3
import sys
from collections.abc import Callable, Iterator
from typing import Any

import sd_handoff_rows
import sd_lib
from sd_main_base import STORE_WHO, Refusal, UsageError
from sd_main_config import resolve_kind, status_filter, store_fields
from sd_main_plugin import described, registry
from sd_main_sections import (
    PLACEHOLDER,
    SMUGGLED_HEADING,
    body_headings,
    check_title,
    declared_sections,
    edit_sections,
    ends_outside_a_fence,
    fenced_headings_only,
    frontmatter_span,
    note_heading_lines,
    refuse_below_floor,
    refuse_human_only,
    refuse_moved_headings,
    refuse_protected,
    render_value,
    renderer_lines,
    section_span,
)


def parse_fields(
        pairs: list[str], fields: list[str]) -> dict[str, str | list[str]]:
    """`NAME=VALUE` for a scalar, `NAME+=VALUE` repeated for a block sequence.

    The two spellings exist so that a repeat stays an error where a repeat is a
    typo. Accumulating every duplicate `=` into a list instead would have made
    `--field score=7 --field score=8` a two-item list rather than the mistake
    it plainly is, and no manifest key can tell those apart -- which is the
    reason this is a CLI spelling and not a ninth `kinds.*` key. The count of
    eight keys stays where it is.

    `+=` is unambiguous against a value that contains one: the field name is
    matched before the separator, and `[A-Za-z0-9_-]+` cannot hold a `+`, so
    `note=a+=b` splits on the `=` and keeps `a+=b` whole.
    """

    values: dict[str, str | list[str]] = {}
    for pair in pairs:
        head, sep, tail = pair.partition("+=")
        if sep and "=" not in head:
            field, value, append = head, tail, True
        elif "=" in pair:
            field, _, value = pair.partition("=")
            append = False
        else:
            raise UsageError(f"{pair!r} is not field=value or field+=value")
        if field not in fields:
            raise Refusal(
                f"the kind declares no field {field!r} (it declares {', '.join(fields)})")
        if field in values:
            existing = values[field]
            if not append or not isinstance(existing, list):
                raise UsageError(
                    f"{field!r} is given twice;"
                    " use `+=` on every one of them to build a list")
            existing.append(value)
        else:
            values[field] = [value] if append else value
    return values


def read_pair_file(flag: str, name: str, path: str) -> str:
    """The text for one `--field-file` or `--section-file`, read from disk.

    Prose on a command line has already been through a shell, and a backtick
    there is a command substitution. The loss is silent: the note is written,
    it just comes out with the words between the backticks missing, under
    somebody's name. That is why the tips skill passed its tip text to `pack.py`
    as `--tip-file`, and why it could not move to `sd store add` until this
    existed -- moving it inline would have reintroduced exactly the loss the
    flag was added to prevent.

    `.strip()`, and the refusal on an empty result, are the incumbent's
    (`resolve_text_pairs`, `sd-writing/scripts/pack.py:2226`). Kept rather
    than reconsidered: both writers are live until 10b lands, and the notes
    they write have to stay identical while that is true.
    """

    if not path:
        raise UsageError(f"{flag} {name}: no path after the separator")
    try:
        text = pathlib.Path(path).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as error:
        raise Refusal(f"{flag} {name}: cannot read {path}: {error}") from None
    if not text:
        raise Refusal(
            f"{flag} {name}: {path} is empty; a note written from it would be too")
    return text


def resolve_pair_files(
        entries: list[tuple[bool, str]], flag: str, *, sequences: bool) -> list[str]:
    """`NAME=PATH` entries replaced by `NAME=<the file's text>`, in order.

    The result goes through the same parser the inline spelling goes through,
    so a file-supplied value meets the same refusals -- a smuggled `## `
    heading, a field the kind does not declare, a `+=` on a field something
    compares as a scalar -- rather than reaching the write down a second,
    laxer path.

    Re-spelling the pair rather than splitting it here is what makes that
    sharing safe, and it is safe because a name holds neither `=` nor `+`:
    both parsers partition on the *first* separator, so file text carrying an
    `=` or a `+=` of its own stays whole.
    """

    out: list[str] = []
    for from_file, pair in entries:
        if not from_file:
            out.append(pair)
            continue
        head, sep, path = pair.partition("+=")
        if not (sequences and sep and "=" not in head):
            head, sep, path = pair.partition("=")
        if not sep:
            spellings = "name=path or name+=path" if sequences else "name=path"
            raise UsageError(f"{pair!r} is not {spellings}")
        out.append(f"{head}{sep}{read_pair_file(flag, head, path)}")
    return out


def render_field(field: str, value: str | list[str]) -> str:
    """One frontmatter line, or a key and the block sequence under it.

    The empty list renders as a bare `key:`, which a YAML reader gives back as
    `None` and **not** as `[]` -- those are different values, and an earlier
    version of this comment claimed they were the same. The bare form is still
    the right one to write: it is what every note in the corpus carries for a
    list nobody has filled in yet, and `used-by:` and `my-rating:` are written
    exactly that way by the tool this replaces.

    No CLI input reaches here with an empty list -- `parse_fields` appends
    a value for every `+=`, so a list it builds holds at least one item. This
    branch is `render_field`'s contract rather than a shape `add` produces.
    """

    if not isinstance(value, list):
        rendered = render_value(value)
        # `key:`, not `key: `, when there is no value. Both read back as None,
        # but no note in the corpus carries the trailing space and the tool
        # this replaces never wrote one -- so writing it would make every note
        # `sd` adds distinguishable from every note beside it, on whitespace.
        return f"{field}: {rendered}\n" if rendered else f"{field}:\n"
    return f"{field}:\n" + "".join(f"  - {render_value(item)}\n" for item in value)


def parse_sections(pairs: list[str]) -> dict[str, str]:
    """`NAME=TEXT`, once per section.

    Text carrying its own `## ` line is refused. `store_add` compares the
    template's headings against `sections.order` *after* the fill, so a heading
    smuggled in through section text would either fail that comparison with a
    message about the template -- which would be innocent -- or, if it happened
    to match, write a note with two headings of the same name.
    """

    filled: dict[str, str] = {}
    for pair in pairs:
        if "=" not in pair:
            raise UsageError(f"{pair!r} is not section=text")
        name, _, text = pair.partition("=")
        name = name.strip()
        if not name:
            raise UsageError(f"{pair!r} names no section")
        if name in filled:
            raise UsageError(f"section {name!r} is given twice")
        # `^ {0,3}## `, not `startswith`. CommonMark renders a heading
        # indented by up to three spaces, so `   ## Score` reaches Obsidian
        # as a heading while `body_headings` -- which reads column 0 -- does
        # not see it. A `## ` line is text only where `fenced_headings_only`
        # can tell it renders as code (sd:10784).
        lines = renderer_lines(text)
        if any(SMUGGLED_HEADING.match(line) for line in lines):
            if not fenced_headings_only(lines):
                raise Refusal(
                    f"section {name!r} carries its own `## ` heading;"
                    " section text is the body under a heading, not more headings")
        # Every text closes the fences it opens: one left open hides the headings below it, and the
        # next section's opener closes it, so that section's fenced `## ` line reads as a heading
        # (ruling round, sd:10784).
        if not ends_outside_a_fence(lines):
            raise Refusal(f"section {name!r} leaves a code fence open; close it in the section text")
        filled[name] = text
    return filled


def fill_placeholders(body: str, title: str) -> str:
    """`{{title}}`, and nothing else.

    A note's own title is the one thing a template cannot state and every note
    in the corpus carries -- `# The title` under the frontmatter, written by
    `pack.py` from the same string that names the file. Without this the
    template either omits the H1, making every note `sd` adds differ from the
    ones beside it, or hardcodes one title for all of them.

    Deliberately one name rather than a templating language. Every other value
    a note needs is already a `--field` or a `--section`, and a second engine
    for rendering notes is what `sections.template` exists to avoid.

    A placeholder that is not `{{title}}` is refused rather than left in place.
    Leaving it would ship `{{titel}}` as literal text into every note written
    from that template, and the first person to notice would be reading the
    note, not the template.
    """

    # The template is scanned *before* the substitution, never after. Scanning
    # the result would put the note's own title through the check: a tip
    # actually called "About {{x}} syntax" would be refused, and the name of a
    # note would decide whether it could be written at all.
    for stray in PLACEHOLDER.finditer(body):
        if stray.group(1) != "title":
            raise Refusal(
                f"the template carries {stray.group(0)!r}, and `{{{{title}}}}`"
                " is the only placeholder there is")
    return body.replace("{{title}}", title)


def fill_sections(body: str, filled: dict[str, str]) -> str:
    """Section text placed under the headings the template already renders.

    The text goes immediately after its `## Heading` line, above whatever the
    template puts there. A template's own content is boilerplate the plugin
    chose to ship, and dropping it would make `--section` a silent template
    override rather than a way to fill one in.

    A heading the template does not render is refused rather than appended. An
    appended section would sit outside `sections.order`, which the check above
    has just compared against the template -- so `add` would be writing a note
    whose shape its own manifest says is wrong.
    """

    if not filled:
        return body
    rendered = body_headings(body)
    for name in filled:
        if name not in rendered:
            raise Refusal(
                f"the template renders no `## {name}` heading"
                f" (it renders {', '.join(rendered) or 'none'})")
    out: list[str] = []
    for line in renderer_lines(body, keepends=True):
        out.append(line)
        if not line.startswith("## "):
            continue
        text = filled.get(line[3:].strip())
        if text is None:
            continue
        # The heading's own line ending, never a hardcoded "\n" -- the same
        # rule `edit_section` follows. A CRLF template took LF-terminated text
        # and came back with both endings in one file.
        ending = line[len(line.rstrip("\r\n")):] or "\n"
        out.append(ending + ending.join(renderer_lines(text.rstrip("\r\n"))) + ending)
    return "".join(out)


def read_template(root: pathlib.Path, template: str) -> str:
    """The kind's template, read from the plugin checkout.

    Read at every `add` rather than cached at registration, for the reason
    `resolve_kind` re-reads the manifest: the registry holds a path and the
    checkout holds the truth, so editing a template takes effect on the next
    write with no re-registration.
    """

    path = root / template
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise Refusal(f"cannot read the template {path}: {error}") from None


def refuse_scalar_lists(kind: dict[str, object], values: dict[str, str | list[str]]) -> None:
    """Three things read a field's value as a scalar.

    The floor compares it to a number, `status` walks the transition graph with
    it, and `unique-fields` compares it across the base. A list in any of those
    is not a value they can act on, so it is refused by name here rather than
    reaching them as a `list` where a `str` was expected.
    """

    floors = kind.get("floor") or {}
    assert isinstance(floors, dict)
    unique = kind.get("unique-fields") or []
    assert isinstance(unique, list)
    scalar_only = {"status", *(str(f) for f in floors), *(str(f) for f in unique)}
    for field, value in values.items():
        if isinstance(value, list) and field in scalar_only:
            raise Refusal(
                f"{field!r} is compared as a single value"
                " (by `status`, `floor` or `unique-fields`), so `+=` cannot build a list on it")


def rendered_body(kind: dict[str, object], root: pathlib.Path, title: str, given: list[tuple[bool, str]]) -> str:
    """A new note's body: the kind's template, its title and the `--section` text `given`."""

    sections = kind.get("sections") or {}
    assert isinstance(sections, dict)
    template = sections.get("template")
    if template is None:
        raise Refusal("the kind declares no `sections.template`, so there is nothing to render")
    titled = fill_placeholders(read_template(root, str(template)), title)
    body = fill_sections(
        titled,
        parse_sections(
            resolve_pair_files(given, "--section-file", sequences=False)))

    order = declared_sections(kind)
    # The template's own headings, read before the fill and with no fence model: section text may hold
    # a fenced `## ` line, which `parse_sections` has vetted, and a `## ` line of the template counts
    # fenced or not, as it did before sd:10784.
    rendered = body_headings(titled)
    if order and rendered != order:
        # The first thing in this rollout that gives `sections.order` a
        # consequence. `validate_sections` never opens the template, so until
        # now an order naming headings the template does not produce registered
        # clean and stayed wrong silently.
        raise Refusal(
            f"`sections.order` declares {order} but the template renders {rendered}")
    # The fill moves no heading: a fence one section leaves open would hide or expose another's.
    # Checked after the order, whose refusal names a template fault the fence scan only guesses at.
    refuse_moved_headings(titled, body, [])
    return body


def store_add(args: argparse.Namespace) -> int:
    row = added(args.kind, args.title, args.field or [], args.section or [], args.body_file)
    print(f"added item {row['id']} at {row['path']}")
    return 0


def added(reference: str, title: str, pairs: list[tuple[bool, str]], sections: list[tuple[bool, str]],
          body_file: str | None = None) -> dict[str, Any]:
    """`store add`, for the dashboard's process too (sd:15112): a new row, its body rendered from the kind's template as a
    note's is. Each field and section is `(from a file, text)`, as the options parse. It reads no vault (sd:5133)."""

    kind, _, name, root = resolve_kind(reference)
    fields = store_fields(kind)
    values = parse_fields(
        resolve_pair_files(pairs, "--field-file", sequences=True), fields)
    for field in values:
        refuse_protected(kind, field, "add")
    refuse_scalar_lists(kind, values)
    stage = values.pop("status", None)
    assert not isinstance(stage, list)  # refuse_scalar_lists refused it
    if "status" in fields:
        refuse_human_only(kind, stage or str(kind["initial-status"]), DB_HUMAN)
    check_title(title)
    if body_file is not None and sections:
        raise UsageError("--body-file is the whole body; give it or --section, not both")
    body = rendered_body(kind, root, title, sections) if body_file is None else sectioned(kind, whole_body(body_file))
    # Every declared field, as `add` writes every key of a note; an empty one is `None`, as `key:` reads.
    held = {field: values.get(field) for field in fields if field != "status"}
    with db_store(name) as (records, rules, connection):
        # The plugin's checkout, so the row is not Unassociated on Today (sd:15029).
        row: dict[str, Any] = records.add_row(connection, rules, title=title, who=STORE_WHO,
                                              fields=held, body=body, stage=stage, repo=str(root))
    return row


def whole_body(path: str) -> str:
    """A row's whole body from a file, or stdin for `-`, verbatim: no template, no `## ` split (sd:11253).

    A routine prompt carries its own headings and frontmatter, so nothing in it is read as a section."""

    try:
        raw = sys.stdin.buffer.read() if path == "-" else pathlib.Path(path).read_bytes()
        text = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise Refusal(f"--body-file {path}: {error}") from None
    if not text.strip():
        raise Refusal(f"--body-file {path} is empty")
    return text


def sectioned(kind: dict[str, object], body: str) -> str:
    """`body`, refused when the kind declares sections and the section commands could not read it.

    A whole body skips the template, so it must still carry the declared `## ` headings, once each and
    in order, as `get --section` and `set-section` find them, and end outside a code fence (sd:11909)."""

    order = declared_sections(kind)
    if not order:
        return body
    lines = renderer_lines(body)
    found = [title for _, title in note_heading_lines(lines, 0)]
    if found != order:
        raise Refusal(f"the kind declares the sections {order}, but the whole body carries {found}")
    if not ends_outside_a_fence(lines):
        raise Refusal("the whole body ends inside an open code fence; close it")
    return body


def routine_files(root: pathlib.Path) -> tuple[dict[str, str], list[str]]:
    """`<root>/<title>/SKILL.md` texts by title, and why each one that cannot be read was not.

    A folder with no SKILL.md is not a routine and is passed over; a SKILL.md that is a link, or a
    folder that is one, is refused, so nothing outside `root` is read."""

    found: dict[str, str] = {}
    problems: list[str] = []
    for folder in sorted(root.iterdir()):
        skill = folder / "SKILL.md"
        if not (folder.is_dir() and os.path.lexists(skill)):
            continue
        if folder.is_symlink() or skill.is_symlink() or not skill.is_file():
            problems.append(f"{folder.name}: SKILL.md is not a regular file in its own folder")
            continue
        try:
            check_title(folder.name)
            found[folder.name] = whole_body(str(skill))
        except (Refusal, UsageError) as error:
            problems.append(f"{folder.name}: {error}")
    return found, problems


def store_import(args: argparse.Namespace) -> int:
    """Rows of a kind from `<DIR>/<title>/SKILL.md`, each body verbatim, written once (sd:11253).

    A row already holding its file's text is left alone, so a second import writes nothing. A row whose
    body differs (edited in sd, or the file changed since) is never overwritten: the import refuses
    before any write, naming it. The new rows are one transaction: all of them or none. A first stage
    `human-only` reserves for a person refuses the import, as it refuses `store add` (sd:11908)."""

    kind, _, name, checkout = resolve_kind(args.kind)
    root = pathlib.Path(args.dir)
    if not root.is_dir():
        raise Refusal(f"{args.dir} is not a directory")
    found, problems = routine_files(root)
    for title in list(found):
        try:
            sectioned(kind, found[title])
        except Refusal as error:
            problems.append(f"{title}: {error}")
            del found[title]
    held = {field: None for field in store_fields(kind) if field != "status"}
    # Read and written in one transaction, so a row another writer adds meanwhile is seen, not raced.
    with db_store(name) as (records, rules, connection), records.transaction(connection):
        fresh, same = [], []
        for title, text in found.items():
            try:
                row = records.get_row(connection, kind=name, title=title)
            except records.MissingItem:
                fresh.append(title)
                continue
            if row["body"] == text:
                same.append(title)
            else:
                problems.append(f"{title}: item {row['id']} holds another body; edit it in sd, not by import")
        if problems:
            raise Refusal("nothing imported: " + "; ".join(problems))
        if fresh and "status" in store_fields(kind):  # a new row starts where `store add` would (sd:11908)
            refuse_human_only(kind, str(kind["initial-status"]), DB_HUMAN)
        made = [records.add_row(connection, rules, title=title, who=STORE_WHO, fields=held, body=found[title],
                                repo=str(checkout)) for title in fresh]
    for row in made:
        print(f"added item {row['id']} at {row['path']}")
    for title in same:
        print(f"{title} unchanged")
    return 0


def set_request(args: argparse.Namespace,
                kind: dict[str, object]) -> tuple[dict[str, str], dict[str, str], list[str]]:
    """`set`'s fields and sections, each checked against the kind: `(scalars, filled, order)`."""

    declared = store_fields(kind)
    if args.field is not None:
        pairs = [f"{args.field}={args.value}"]
    else:
        pairs = resolve_pair_files(args.fields or [], "--field-file", sequences=False)

    values = parse_fields(pairs, declared)
    scalars: dict[str, str] = {}
    for field, value in values.items():
        if isinstance(value, list):
            # `add` can build a block sequence because it renders the whole
            # block; `set` edits one line in place and a sequence is several.
            raise Refusal(
                f"{field!r} was given with `+=`, which builds a block sequence;"
                " `set` edits a note by the line and cannot write one")
        scalars[field] = value

    order = declared_sections(kind)
    filled = parse_sections(
        resolve_pair_files(args.section or [], "--section-file", sequences=False))
    if filled and not order:
        raise Refusal(f"the kind {args.kind!r} declares no sections to edit")
    for section in filled:
        if section not in order:
            raise Refusal(
                f"the kind declares no section {section!r}"
                f" (it declares {', '.join(order)})")
    if not scalars and not filled and args.body_file is None:
        raise UsageError(
            "give `FIELD VALUE`, or --field NAME=VALUE, or --section NAME=TEXT, or --body-file PATH")

    for field, value in scalars.items():
        refuse_protected(kind, field, "set")
        refuse_below_floor(kind, field, value)
    return scalars, filled, order


def store_set(args: argparse.Namespace) -> int:
    """Fields and `## ` sections of one row, in one write at the revision it was read at.

    Several fields in one call rather than one per call, and sections
    alongside them, because the write is then one instead of three: three
    calls in a row can stop after the first, leaving a row published with no URL.

    `set-section` is the verb for a row whose sections change and whose
    fields do not, and its two positionals say that where `set`'s four cannot.

    Every refusal runs against every supplied field before anything is
    written.
    """

    # The shape of the invocation first, before the manifest is resolved or the
    # database is touched. Whether the two spellings were mixed is a property of
    # the command line alone, and answering it with "no note titled 'T'" tells
    # the caller about the wrong thing -- and with exit 1 where the mistake is
    # an exit 2.
    #
    # The positional shorthand becomes one more pair, so a single code path
    # validates and writes both spellings. Mixing them is refused rather than
    # merged: `set k t status published --field status=draft` has no reading
    # that is obviously right, and picking one silently is how a note ends up
    # holding the value its author did not type.
    if args.field is not None and args.fields:
        raise UsageError(
            "give either the positional `FIELD VALUE` or"
            " --field/--field-file, not both")
    if args.field is not None and args.value is None:
        raise UsageError("the positional form is `set KIND TITLE FIELD VALUE`")
    if args.body_file is not None and args.section:
        raise UsageError("--body-file is the whole body; give it or --section, not both")

    refuse_blank_revision(args)
    kind, _, name, _ = resolve_kind(args.kind)
    scalars, filled, order = set_request(args, kind)
    if args.approval is not None:
        return set_approved(args, name, scalars, filled)
    stage = scalars.pop("status", None)
    if stage is not None:
        refuse_human_only(kind, stage, DB_HUMAN)
    # sd:13710: a whole body (a routine's prompt) replaces the row's, checked as `add` checks it.
    whole = None if args.body_file is None else sectioned(kind, whole_body(args.body_file))
    with db_store(name) as (records, rules, connection):
        row = records.get_row(connection, kind=name, title=args.title)
        body = whole if whole is not None else edit_sections(row["body"], filled, order) if filled else None
        done = records.edit_row(connection, row["id"], rules, revision=read_revision(args, row), who=STORE_WHO,
                                stage=stage, fields=scalars, body=body)
    if done["revision"] == row["revision"]:
        print(f"item {row['id']} already holds that")
    else:
        print(f"set {', '.join([*(['status'] if stage else []), *scalars, *filled, *(['body'] if whole else [])])}"
              f" in item {row['id']}")
    return 0


def set_approved(args: argparse.Namespace, name: str, scalars: dict[str, str], filled: dict[str, str]) -> int:
    """`set KIND ID,ID status STAGE --approval Q`: a move the operator approved on the dashboard (sd:14364).

    Every check on the approval is `records.move_approved`'s, in the
    transaction that moves the rows; here only the command's shape.
    """

    ids = [part.strip() for part in args.title.split(",")]
    if not all(re.fullmatch(r"[0-9]{1,18}", part, re.ASCII) for part in ids):
        raise UsageError("--approval takes item ids for TITLE, as `4591,4592`")
    if set(scalars) != {"status"} or filled or args.revision is not None:
        raise UsageError("--approval moves the stage alone: give `status STAGE` and no other field, section or revision")
    with db_store(name) as (records, rules, connection):
        from sd_db import sessions  # noqa: PLC0415 - `db_store` put the checkout's lib/ on the path
        moved = records.move_approved(connection, map(int, ids), rules, approval=args.approval, stage=scalars["status"],
                                      who=STORE_WHO, session=sessions.harness() or getpass.getuser())
    for item in dict.fromkeys(map(int, ids)):
        print(f"set status in item {item}" if item in moved else f"item {item} already holds that")
    return 0


def refuse_blank_revision(args: argparse.Namespace) -> None:
    """Refuse a `--revision` that is blank or padded: no stored revision is."""

    if args.revision is not None and (not args.revision or args.revision != args.revision.strip()):
        raise UsageError("--revision takes the revision `sd store get --json` reported, as printed")


def read_revision(args: argparse.Namespace, row: dict[str, Any]) -> str:
    """The revision an edit is based on: `--revision` when given, else the row as read here.

    Reading the row inside the write guards only that write. An editor that
    read the note earlier passes the revision `get --json` reported, so a
    write between its read and this one refuses instead of being erased
    (sd:10621).
    """

    if args.revision is None:
        return row["revision"]
    return args.revision


def section_request(args: argparse.Namespace,
                    kind: dict[str, object]) -> tuple[dict[str, str], list[str]]:
    """`set-section`'s sections, each one the kind declares: `(filled, order)`."""

    order = declared_sections(kind)
    if not order:
        raise Refusal(f"the kind {args.kind!r} declares no sections to edit")
    filled = parse_sections(
        resolve_pair_files(args.section or [], "--section-file", sequences=False))
    if not filled:
        raise UsageError("give at least one --section NAME=TEXT or --section-file NAME=PATH")
    for section in filled:
        if section not in order:
            raise Refusal(
                f"the kind declares no section {section!r}"
                f" (it declares {', '.join(order)})")
    return filled, order


def store_set_section(args: argparse.Namespace) -> int:
    """One or more `## ` sections of one row, in one write at the revision it was read at.

    There is no `--force` and no way to create a section the manifest does not
    declare. `sections.order` is what `add` renders the template against, and a
    section outside it would be a row whose shape its own manifest calls wrong.
    """

    refuse_blank_revision(args)
    kind, _, name, _ = resolve_kind(args.kind)
    filled, order = section_request(args, kind)
    with db_store(name) as (records, rules, connection):
        row = records.get_row(connection, kind=name, title=args.title)
        body = edit_sections(row["body"], filled, order)
        done = records.edit_row(connection, row["id"], rules, revision=read_revision(args, row), who=STORE_WHO,
                                stage=None, fields={}, body=body)
    if done["revision"] == row["revision"]:
        print(f"item {row['id']} already holds that")
    else:
        print(f"set {', '.join(filled)} in item {row['id']}")
    return 0


def listing(reference: str, status: str | None = None, *,
            full: bool = False) -> tuple[dict[str, object], list[dict[str, Any]], list[dict[str, Any]]]:
    """`store list`, for the dashboard's process too (sd:15112): the kind, its rows, and each row's `--json` entry."""
    kind, _, name, _ = resolve_kind(reference)
    wanted = status_filter(kind, status)
    with db_store(name, write=False) as (records, _, connection):
        found = records.list_rows(connection, name, stage=wanted)
    listed = []
    for row in found:
        held = db_fields(kind, row)
        entry = {"title": pathlib.PurePosixPath(row["path"]).stem,
                 **{field: "" if held[field] is None else held[field] for field in store_fields(kind)}}
        if full:
            entry["body"] = row["body"]
        listed.append(entry)
    return kind, found, listed


def store_list(args: argparse.Namespace) -> int:
    """Every row of one kind. `--full` adds the body: under `--json` each row gains a `body` key,
    and as plain text each row prints whole, frontmatter block first, the way `store get` prints one.

    `get` reports every field of the row; a listing is a table, so it holds the
    kind's declared fields only.
    """

    kind, found, listed = listing(args.kind, args.status, full=args.full)
    fields = store_fields(kind)
    if args.json:
        json.dump(listed, sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
        return 0
    for row, entry in zip(found, listed, strict=True):
        if args.full:
            text = db_text(kind, row)
            print(f"=== {entry['title']} ===")
            sys.stdout.write(text if text.endswith("\n") else text + "\n")
            print()
        else:
            print("\t".join([*(", ".join(entry[field]) if isinstance(entry[field], list)
                               else entry[field] or "?" for field in fields), entry["title"]]))
    print(f"# {len(listed)} row(s)", file=sys.stderr)
    return 0


def section_of(kind: dict[str, object], args: argparse.Namespace, read: Callable[[], str]) -> str:
    """The text under one declared `## ` section of a note, or "" when the note lacks it.

    `read` gives the whole note, called once the arguments are known good.
    """

    order = declared_sections(kind)
    if args.section not in order:
        raise Refusal(
            f"the kind declares no section {args.section!r}"
            f" (it declares {', '.join(order) or 'none'})")
    # The frontmatter is YAML and keeps its own line rule; the body below it
    # is split as a renderer splits it (`renderer_lines`).
    block, _, close = frontmatter_span(read())
    lines = [*block[:close + 1], *renderer_lines("".join(block[close + 1:]), keepends=True)]
    span = section_span(lines, note_heading_lines(lines, close + 1), args.section)
    if span is None:
        return ""
    start, end = span
    return "".join(lines[start + 1:end]).strip("\r\n")


def store_get(args: argparse.Namespace) -> int:
    """One row: its fields and its whole body.

    This is the only thing `interface = 1` promises beyond the exit codes, so
    `--json` reports **every** field the row carries rather than the subset the
    kind declares. A row that grew a field the manifest has not caught up with
    is exactly the case a caller needs to see, and filtering to the declared
    list would hide it while looking complete.
    """

    if args.field is not None and (args.section or args.json):
        raise UsageError("--field prints one value; give it without --section or --json")
    kind, _, name, _ = resolve_kind(args.kind)
    with db_store(name, write=False) as (records, _, connection):
        row = records.get_row(connection, kind=name, title=args.title)
    if args.field is not None:
        # A job reads its routine's prompt this way (sd:11253): the body exactly as stored, nothing added.
        if args.field == "body":
            sys.stdout.write(row["body"])
            return 0
        held = db_fields(kind, row)
        if args.field not in held:
            raise Refusal(f"the row carries no field {args.field!r}")
        value = held[args.field]
        print("\n".join(value) if isinstance(value, list) else "" if value is None else value)
        return 0
    if args.section:
        section_body = section_of(kind, args, lambda: db_text(kind, row))
        if args.json:
            # The revision rides with the text, read in the same query, so a
            # `set-section --revision` writes back only over what was read.
            json.dump({"section": args.section, "text": section_body, "revision": row["revision"]},
                      sys.stdout, indent=2, sort_keys=True)
            sys.stdout.write("\n")
        elif section_body:
            print(section_body)
        return 0
    if args.json:
        json.dump(
            {"kind": args.kind, "title": args.title, "path": row["path"],
             "fields": db_fields(kind, row), "body": row["body"], "revision": row["revision"]},
            sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
        return 0
    print(f"=== {args.title} ===")
    sys.stdout.write(db_text(kind, row))
    return 0


# --- the `db` driver (sd:3975) ---------------------------------------------
#
# Under `store.driver: db` the rows are the source, so these verbs read and
# write rows through `sd_db.records` and read no vault. The library checks the stage
# graph, floors, unique fields and the revision. It leaves `human-only` and `protected-fields` to its
# callers: the dashboard is the operator and may make those moves, and
# `sd store` is how an agent writes, so they are checked here.

DB_HUMAN = "the operator makes that move on the dashboard, or approves a list there for `sd store set --approval`"


@contextlib.contextmanager
def db_store(name: str, *, write: bool = True) -> Iterator[tuple[Any, Any, Any]]:
    """`(records, rules, connection)` for kind `name`; an sd_db refusal leaves as a `Refusal`.

    The rules come from the plugin list this process reads, the entries
    `sd plugin list --json` prints. A database that cannot open refuses: an
    empty listing would read as "no rows", which is not what is known.
    """

    # Imported here, once `library` has put the checkout's lib/ on the path.
    sd_db = sd_handoff_rows.library()
    from sd_db import records  # noqa: PLC0415
    from sd_db.errors import SdDbError  # noqa: PLC0415
    from sd_db.workflow import WorkflowError  # noqa: PLC0415
    try:
        rules = records.rules_for(name, home=pathlib.Path.home(),
                                  entries=described(registry(sd_lib.machine_config())))
    except WorkflowError as error:
        raise Refusal(str(error)) from None
    try:
        connection = sd_db.connect(write=write)
    except Exception as error:  # noqa: BLE001 - every failure to open is a refusal
        raise Refusal(f"the `db` store driver cannot open the database: {error}") from None
    try:
        yield records, rules, connection
    except (SdDbError, sqlite3.Error) as error:
        raise Refusal(f"the `db` store driver: {error}") from None
    finally:
        connection.close()


def db_fields(kind: dict[str, object], row: dict[str, Any]) -> dict[str, Any]:
    """A row's fields as its note carries them: `status` is the stage, declared fields first."""

    held = {key: value for key, value in row["fields"].items() if key != "kind"}
    first = {field: row["stage"] if field == "status" else held.pop(field, None)
             for field in store_fields(kind)}
    return {**first, **dict(sorted(held.items()))}


def db_text(kind: dict[str, object], row: dict[str, Any]) -> str:
    """A row as a note: its fields in a frontmatter block, then its body verbatim."""

    block = "".join(
        render_field(field, value if isinstance(value, list) else "" if value is None else str(value))
        for field, value in db_fields(kind, row).items())
    return f"---\n{block}---\n{row['body']}"


class Pair(argparse.Action):
    """`--x` and `--x-file` accumulate into one list, in command-line order.

    Two `action="append"` options with separate destinations would have made
    the order of a block sequence depend on which spelling supplied each item
    rather than on where it was typed: `--field tags+=a --field-file tags+=b
    --field tags+=c` would write a, c, b. A note's tag order is visible in its
    frontmatter, and a reordering here is a diff nobody asked for that nothing
    downstream would call wrong: the note still parses, so
    the silence is not evidence. `migrate-golden-corpus` used to be the witness
    that would have caught it; the bracket was spent and deleted on 2026-09-02,
    which is why this is pinned by a test rather than left to the writer.

    `const` carries which spelling matched, not `option_string`: argparse
    accepts an unambiguous prefix of a long option, and deciding what a value
    *means* by matching the text of the flag makes that abbreviation a
    behaviour change.

    The file is not opened here. An unreadable path is a `Refusal` (exit 1),
    and anything raised inside an action reaches the user as an argparse error
    (exit 2) instead, so the reading happens in the handler where the exit
    codes `interface = 1` promises still hold.
    """

    def __call__(self, parser: argparse.ArgumentParser, namespace: argparse.Namespace,
                 values: object, option_string: str | None = None) -> None:
        entries = getattr(namespace, self.dest, None)
        if entries is None:
            entries = []
            setattr(namespace, self.dest, entries)
        entries.append((bool(self.const), str(values)))
