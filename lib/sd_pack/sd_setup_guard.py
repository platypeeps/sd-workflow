#!/usr/bin/env python3
"""The Dependabot guard `sd-review setup-github` emits, and the `--check` diff.

Seven consumers hand-wrote a Dependabot `ignore:` entry for the review-route
pin, in six wordings, five of them reciting a fix commit and a pull request
number beside the real pin -- prose that was stale the day the pin moved past
the commit it cited. Nothing in the pack had ever emitted the entry, so "diff
the file against what the pack writes" was a diff against nothing. This module
is the one copy: `lib/sd_pack/sd_setup_github.py` writes it beside the workflow, and
`--check` reads both back.

Text in, text out. Nothing here opens a file for writing -- the installer is
the one writer in the lane, and `tests/test_sd_review_boundary.py` counts its
write sites -- and nothing here parses YAML: a consumer's `dependabot.yml`
carries comments the pack does not own, and a round-trip through a YAML
library would drop them. The transform finds every github-actions entry, its
`ignore:` list and each item naming the action by indentation, and touches
those lines and no others.

The pack ships two actions, and which one a consumer pins is the consumer's
business: `review-route` for the review lane, `docs-gate` for the docs one.
Writing is per-action -- `rendered` renders the action it is given, and
`setup-github` gives it review-route, the action it installs. Reading is not:
`guard_state` answers about whichever of the pack's actions the file guards,
because the reader is also what a fleet census counts with, and a census that
knows only one action reports the other's consumers as unguarded.
"""

from __future__ import annotations

import difflib
import pathlib
import re
from typing import Any, Iterable, Mapping, TextIO

DEPENDABOT_RELATIVE_PATH = pathlib.Path(".github") / "dependabot.yml"

#: The modes that may carry the routing lane (R10-D5 in `lib/sd_pack/sd_rules.py`).
#: `minimal` is in it since the operator's 2026-09-30 ruling (sd:1292): it is
#: written by hand and never produced by detection, so it says the operator
#: administers the repository and chose to keep it quiet. `guest` is detection's
#: fallback -- control of the repository was not established -- and stays out.
#: `setup_github` and `report_mode` both read this, so `--check` agrees with
#: the installer (sd:1285).
LANE_MODES = frozenset({"full", "minimal"})


class GuardError(Exception):
    """The file has no place for the guard; the message names why."""


#: Every slug the pack's actions have lived under, the one written first.
#: Readers accept each: a consumer pinned before sd:7633 still names the old
#: one. A guard is per slug, because Dependabot matches the dependency name:
#: a workflow that still names the old slug needs the old guard (sd:7633).
ACTION_SLUGS = ("platypeeps/sd-workflow", "platypeeps/sd-ai-command-pack")
ACTIONS_PREFIX = f"{ACTION_SLUGS[0]}/actions"
_PREFIXES = "|".join(re.escape(f"{slug}/actions") for slug in ACTION_SLUGS)

#: Every action a consumer may pin, in the order a reader meets them. Enumerated
#: here rather than assumed to be one: `actions/docs-gate` had a consumer, a
#: correct hand-written guard and no entry in this module, so `guard_state()`
#: called that guard `absent` and a fleet census miscounted it. It ran the
#: research kit and left the pack with it (sd:13594); its pins name an older
#: commit, so its guard still reads. `tests/test_sd_review_setup_github.py`
#: enumerates `actions/` and fails when an action lands without guard text here.
ACTIONS = ("review-route", "docs-gate")

#: The action `sd-review setup-github` installs, and the one a file with no
#: pack guard at all gains.
DEFAULT_ACTION = "review-route"


def dependency_name(action: str = DEFAULT_ACTION, slug: str = ACTION_SLUGS[0]) -> str:
    """The Dependabot dependency name for one of the pack's actions, under one slug."""

    return f"{slug}/actions/{action}"


def _named(key: str) -> tuple[str, str]:
    """`(action, slug)` for a guard key: an action, under the written slug, or a whole dependency name."""

    slug, _, action = key.rpartition("/actions/")
    return (action, slug) if slug else (key, ACTION_SLUGS[0])


def pinned_slugs(workflows: Iterable[str], action: str = DEFAULT_ACTION) -> tuple[str, ...]:
    """The slugs, in `ACTION_SLUGS` order, under which any of `workflows` names `action`.

    Any mention counts, quoted or not: keeping a guard costs nothing, and
    lifting a needed one lets Dependabot bump a pin (sd:7633).
    """

    texts = tuple(workflows)
    return tuple(slug for slug in ACTION_SLUGS if any(dependency_name(action, slug) in text for text in texts))


def workflow_slugs(root: pathlib.Path, workflow: pathlib.Path, text: str) -> tuple[str, ...]:
    """`pinned_slugs` once `workflow` holds `text`, read with every workflow beside it."""

    return pinned_slugs([text, *sibling_workflows(root, workflow).values()])


def sibling_workflows(root: pathlib.Path, workflow: pathlib.Path) -> dict[str, str]:
    """Every other workflow beside `workflow`, by path relative to `root`.

    One that is not UTF-8 is a GuardError naming it, so callers refuse by
    name rather than raise a traceback (pack sd:7821).
    """

    target = root / workflow
    found = {}
    for path in sorted((root / workflow.parent).glob("*.y*ml")):
        if path == target:
            continue
        rel = str(path.relative_to(root))
        try:
            found[rel] = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as error:
            raise GuardError(f"{rel} is not UTF-8 ({error.reason}), so whether it pins the pack is not known") from error
    return found


DEPENDENCY = dependency_name(DEFAULT_ACTION)
DEPENDENCIES = tuple(dependency_name(action) for action in ACTIONS)

# The guard: a comment and one list item in the consumer's `ignore:` list. It
# names no incident, pull request or SHA on purpose. The reason it exists is
# in that action's own README.md and is cited by path, so this text has
# nothing in it that the next pin move can make false.
#
# One wording per action, because the two differ in more than a name:
# `setup-github` installs the review-route workflow and never the docs-gate
# one, so telling a docs-gate consumer to bump with `setup-github --pin` would
# be telling it to install a workflow it does not use. The shared sentences
# are wrapped by hand, and the tests hold the two apart: each comment cites
# its own README and no other action's.
_PROSE: dict[str, tuple[str, ...]] = {
    "review-route": (
        "# The {repo} pin is set by hand, not by Dependabot. The action",
        "# runs the pack's own code out of the pinned checkout, so a bump is a",
        "# behaviour change across the whole pack, not a version number. Bump it",
        "# deliberately, in its own commit, with",
        "# `sd-review setup-github --pin <sha> --force`. Why the guard exists is",
        "# recorded in the pack at actions/review-route/README.md; this comment",
        "# names no incident, pull request or SHA on purpose, so that it does not",
        "# go stale the next time the pin moves.",
    ),
    "docs-gate": (
        "# The {repo} pin is set by hand, not by Dependabot. The action",
        "# runs the pack's own code out of the pinned checkout, so a bump is a",
        "# behaviour change across the whole pack, not a version number. Bump it",
        "# deliberately, in its own commit; `sd-review setup-github` installs the",
        "# review-route workflow and does not manage this one. Why the guard",
        "# exists is recorded in the pack at actions/docs-gate/README.md; this",
        "# comment names no incident, pull request or SHA on purpose, so that it",
        "# does not go stale the next time the pin moves.",
    ),
}


def guard_lines(action: str = DEFAULT_ACTION) -> tuple[str, ...]:
    """The guard's comment and its one `ignore:` item, for an action or a whole dependency name."""

    action, slug = _named(action)
    if action not in _PROSE or slug not in ACTION_SLUGS:
        raise GuardError(f"{action} is not one of the pack's actions: {', '.join(ACTIONS)}")
    first, *rest = _PROSE[action]
    return (first.format(repo=slug.rpartition("/")[2]), *rest, f'- dependency-name: "{dependency_name(action, slug)}"')


#: The review-route guard, kept as a module constant because `sd-review`'s
#: SKILL.md cites it by name as the one template.
GUARD_LINES = guard_lines(DEFAULT_ACTION)

# A trailing YAML comment is still the entry; missing it read the guard as
# absent and `rendered()` appended a second github-actions entry (sd:1000).
_ENTRY = re.compile(r"""^\s*- package-ecosystem:\s*["']?github-actions["']?(?:\s+#.*)?\s*$""")
_ANY_ENTRY = re.compile(r"^\s*- package-ecosystem:")
_GUARD_ITEM = re.compile(
    rf"""dependency-name:\s*["']?(?P<slug>{"|".join(re.escape(slug) for slug in ACTION_SLUGS)})/actions/"""
    rf"""(?P<action>{"|".join(re.escape(name) for name in ACTIONS)})["']?\s*$"""
)


def _pin_pattern(action: str) -> re.Pattern[str]:
    return re.compile(
        rf"^\s*(?:- )?uses:\s*(?:{_PREFIXES})/{re.escape(action)}@([0-9a-fA-F]{{7,40}})\b",
        re.M,
    )


def guard_block(indent: str, action: str = DEFAULT_ACTION) -> str:
    """The guard at one indentation, newline-terminated."""

    return "".join(f"{indent}{line}\n" for line in guard_lines(action))


def _entry(indent: str, action: str = DEFAULT_ACTION) -> str:
    """One github-actions entry, `- ` at `indent`, carrying the guard."""

    return (
        f'{indent}- package-ecosystem: "github-actions"\n'
        f'{indent}  directory: "/"\n'
        f"{indent}  schedule:\n"
        f'{indent}    interval: "weekly"\n'
        f"{indent}  open-pull-requests-limit: 5\n"
        f"{indent}  ignore:\n" + guard_block(indent + "    ", action)
    )


def minimal_file(action: str = DEFAULT_ACTION) -> str:
    """The whole file, for a repository that has none."""

    return "version: 2\nupdates:\n" + _entry("  ", action)


def read_pin(workflow: str, action: str = DEFAULT_ACTION) -> str | None:
    """The commit the tracked workflow pins the action to, or None."""

    found = _pin_pattern(action).search(workflow)
    return found.group(1) if found else None


def pinned_actions(workflow: str) -> tuple[str, ...]:
    """Which of the pack's actions `workflow` pins, in `ACTIONS` order.

    The reason a census cannot assume review-route: a consumer that pins
    docs-gate and nothing else is guarded by different text, and reading it
    with the wrong action's pattern reports nothing at all.
    """

    return tuple(action for action in ACTIONS if read_pin(workflow, action) is not None)


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _end(lines: list[str], start: int, floor: int) -> int:
    """First index after `start` whose non-blank line sits shallower than `floor`."""

    for index in range(start + 1, len(lines)):
        if lines[index].strip() and _indent(lines[index]) < floor:
            return index
    return len(lines)


def _trim(lines: list[str], start: int, stop: int) -> int:
    """`stop` moved back over trailing blank lines, never past `start`."""

    while stop > start and not lines[stop - 1].strip():
        stop -= 1
    return stop


def _trim_tail(lines: list[str], start: int, stop: int, indent: int) -> int:
    """`stop` moved back over blank lines and comments at `indent`, never past `start`.

    A comment at an item's own indentation, below it, is not the item's: it
    is the next item's leading comment, or the consumer's note on the list.
    Counted as the item's, replacing the guard deleted it (sd:1000).
    """

    while stop > start and (
        not lines[stop - 1].strip()
        or (_indent(lines[stop - 1]) == indent and lines[stop - 1].lstrip().startswith("#"))
    ):
        stop -= 1
    return stop


def _blocks(lines: list[str], first: int, stop: int, indent: int) -> list[tuple[int, int]]:
    """Each `- ` item at `indent` in `lines[first:stop]`, with its leading comments.

    A comment run sitting directly above an item, at the item's indentation,
    is the item's: that is where every hand-written guard put its reasoning,
    and replacing the line without the comment would leave the stale prose
    standing over the fresh item.
    """

    starts = []
    for index in range(first, stop):
        if _indent(lines[index]) == indent and lines[index].lstrip().startswith("- "):
            begin = index
            while begin > first and _indent(lines[begin - 1]) == indent and lines[begin - 1].lstrip().startswith("#"):
                begin -= 1
            starts.append(begin)
    return [
        (begin, _trim_tail(lines, begin, starts[n + 1] if n + 1 < len(starts) else stop, indent))
        for n, begin in enumerate(starts)
    ]


def _guarded(line: str, wanted: str | None) -> str | None:
    """The dependency name this `ignore:` item guards, or None.

    With `wanted` the search is narrowed to one action under any slug, or to
    one whole dependency name; without it any of the pack's actions counts,
    which is what lets a reader say `same` about a docs-gate consumer it was
    never told about.
    """

    found = _GUARD_ITEM.search(line)
    if found is None:
        return None
    name = dependency_name(found.group("action"), found.group("slug"))
    return name if wanted is None or wanted in (name, found.group("action")) else None


#: One placement: (kind, at, until, indent, guarded, matches); see `_place`.
Place = tuple[str, int, int, int, str | None, tuple[tuple[int, int, str], ...]]


def _place(lines: list[str], start: int, wanted: str | None) -> Place:
    """Where the guard goes in the entry at `start`.

    ('replace'|'append'|'ignore', at, until, indent, action, matches).
    `replace` names the block the first guard item occupies, and `action` the
    dependency name that item guards; `append` the index the guard is
    inserted at in an existing `ignore:` list; `ignore` the index a new
    `ignore:` key goes at, with the entry's key indentation. Only `replace`
    carries an action; the other two have found no guard to read one from.

    `matches` is every guard block in the list that `wanted` matches, as
    (begin, end, dependency name), first included. A reader that stopped at
    the first read a reworded old-slug guard behind a pack-worded new one as
    `same`, and the installer dropped it without `--force` (sd:7633).
    """

    key = _indent(lines[start]) + 2
    stop = _end(lines, start, key)
    ignore = next(
        (i for i in range(start + 1, stop) if _indent(lines[i]) == key and lines[i].strip() == "ignore:"),
        None,
    )
    if ignore is None:
        return "ignore", _trim(lines, start, stop), stop, key, None, ()
    first = next((i for i in range(ignore + 1, stop) if lines[i].strip()), stop)
    indent = _indent(lines[first]) if first < stop and _indent(lines[first]) > key else key + 2
    until = _end(lines, ignore, indent) if first < stop else ignore + 1
    blocks = _blocks(lines, ignore + 1, until, indent)
    matches = tuple(
        (begin, end, guarded)
        for begin, end in blocks
        if (guarded := next((found for found in (_guarded(line, wanted) for line in lines[begin:end]) if found),
                            None)) is not None
    )
    if matches:
        begin, end, guarded = matches[0]
        return "replace", begin, end, indent, guarded, matches
    # After the last item, not after a comment trailing it: the guard would
    # take that comment as its own leading comment and read `differs`.
    return "append", blocks[-1][1] if blocks else _trim(lines, ignore + 1, until), until, indent, None, ()


def _places(lines: list[str], wanted: str | None = None) -> list[Place]:
    """One placement per github-actions entry, in file order.

    Dependabot allows a file more than one `github-actions` entry -- separate
    `directory:` scopes, or one scope listed twice -- and each carries its own
    `ignore:` list, so each is a place the guard has to be read from and
    written to. The reader used to take the first match and stop, and reported
    that one entry's answer as though it covered the file: a consumer whose
    second entry was unguarded read `same`, and nothing in the output
    distinguished "one entry, checked" from "three entries, one checked".
    """

    starts = [i for i, line in enumerate(lines) if _ENTRY.match(line)]
    if not starts:
        raise GuardError("no github-actions entry")
    return [_place(lines, start, wanted) for start in starts]


def guard_states(text: str | None, action: str | None = None) -> tuple[str, ...]:
    """One verdict per github-actions entry, in file order.

    The enumerated form of `guard_state`, for a census that has to say how
    many entries it read: `('same', 'absent')` is a file with two entries, one
    of them unguarded, and the single word cannot say that.
    """

    if text is None:
        return ("missing",)
    entries = _verdicts(text, action)
    if entries is None:
        return ("absent",)
    return tuple("absent" if not verdicts else "differs" if "differs" in verdicts.values() else "same"
                 for verdicts in entries)


def _verdicts(text: str, action: str | None) -> list[dict[str, str]] | None:
    """Per github-actions entry, each guard `action` matches: dependency name to `same` or `differs`.

    Every matching guard counts, under each slug, not the first: one reworded
    guard makes its name `differs` however many pack-worded ones sit beside
    it. None when the file has no github-actions entry.
    """

    lines = text.splitlines()
    try:
        places = _places(lines, action)
    except GuardError:
        return None
    entries = []
    for _placement, _at, _until, indent, _guarded, matches in places:
        verdicts: dict[str, str] = {}
        for begin, end, name in matches:
            same = lines[begin:end] == guard_block(" " * indent, name).splitlines()
            verdicts[name] = "differs" if not same or verdicts.get(name) == "differs" else "same"
        entries.append(verdicts)
    return entries


def differing(text: str | None, action: str | None = None) -> tuple[str, ...]:
    """The dependency names, in `ACTION_SLUGS` order, whose guard in `text` differs anywhere.

    What a refusal names: replacing or removing any of them needs `--force`.
    """

    entries = _verdicts(text, action) if text is not None else None
    names = {name for verdicts in entries or [] for name, verdict in verdicts.items() if verdict == "differs"}
    order = [dependency_name(each, slug) for slug in ACTION_SLUGS for each in ACTIONS]
    return tuple(name for name in order if name in names)


#: Worst first: the fold `guard_state` reports, and the order matters because
#: the installer gates on the word. `differs` outranks `absent` because it is
#: what `--force` exists for -- a wording this build would overwrite -- and an
#: entry that merely lacks the guard is added without destroying anything.
_WORST_FIRST = ("missing", "differs", "absent", "same")


def guard_state(text: str | None, action: str | None = None) -> str:
    """'missing' (no file), 'absent' (no guard item), 'same' or 'differs'.

    With no `action` the verdict is about whichever of the pack's actions the
    file guards, so a consumer that pins docs-gate and guards docs-gate reads
    `same` rather than `absent`.

    One word about the whole file, folded from every github-actions entry it
    carries: the worst of them wins, so an unguarded second entry cannot read
    `same` behind a guarded first one. `guard_states` is the enumerated form.
    """

    states = guard_states(text, action)
    return next(verdict for verdict in _WORST_FIRST if verdict in states)


def rendered(text: str | None, action: str = DEFAULT_ACTION, *, slugs: Iterable[str] = ACTION_SLUGS[:1]) -> str:
    """`text` with the guard in place: the one the installer writes and `--check` expects.

    Idempotent: rendering a rendered file changes nothing, which is what lets
    `--check` say `same` by comparing this with the tracked bytes. A file
    whose every entry reads `same` comes back as it is, final newline and
    line endings included, so `guard same` always means the run leaves it
    alone (sd:1000).

    `action` is the one this render is about, and defaults to the action
    `setup-github` installs: a guard for another of the pack's actions is left
    where it stands rather than replaced, because a repository that pins both
    needs both items. Reading is the direction that must not assume one action
    -- see `guard_state`.

    Every github-actions entry in the file gains the guard, not the first one:
    Dependabot applies an `ignore:` list to its own entry, so a file with two
    entries and one guard is a file Dependabot still bumps. Guarding all of
    them is also what makes the transform converge -- a read that folds every
    entry (see `guard_states`) and a write that touches one have no fixed
    point, and `--check` compares this output with the tracked bytes.

    `slugs` are the ones some workflow in the repository names
    (`pinned_slugs`): each gets its own guard, since Dependabot matches the
    dependency name. A guard for an older slug no workflow names goes, so
    moving the last pin moves the guard; one a workflow names stays (sd:7633).
    """

    keep = [slug for slug in ACTION_SLUGS if slug in tuple(slugs)] or [ACTION_SLUGS[0]]
    if text is None:
        text = minimal_file(dependency_name(action, keep[0]))
    for slug in keep:
        text = _rendered(text, dependency_name(action, slug))
    for slug in ACTION_SLUGS[1:]:
        if slug not in keep and set(guard_states(text, dependency_name(action, slug))) != {"absent"}:
            text = _dropped(text, dependency_name(action, slug))
    return text


def _rendered(text: str, action: str) -> str:
    """`text` with one guard in place; `action` is an action or a whole dependency name."""

    if set(guard_states(text, action)) == {"same"}:
        return text
    lines = text.splitlines()
    try:
        places = _places(lines, action)
    except GuardError:
        entries = [i for i, line in enumerate(lines) if _ANY_ENTRY.match(line)]
        if not entries:
            raise GuardError(
                f"{DEPENDABOT_RELATIVE_PATH} has no `- package-ecosystem:` entry to put the "
                "guard beside; add an updates entry or remove the file"
            ) from None
        key = _indent(lines[entries[-1]]) + 2
        at = _trim(lines, entries[-1], _end(lines, entries[-1], key))
        new = _entry(" " * (key - 2), action).splitlines()
        return "\n".join(lines[:at] + new + lines[at:]) + "\n"
    # Last entry first: every placement is an index into `lines`, and editing
    # an earlier entry would move the later ones out from under theirs.
    for placement, at, until, indent, guarded, matches in reversed(places):
        wanted = guarded or action
        if placement == "ignore":
            new = [" " * indent + "ignore:"] + guard_block(" " * (indent + 2), wanted).splitlines()
            stop = at
        else:
            # A second copy of the same guard goes: the first is rewritten,
            # and a reworded copy left behind would read `differs` forever.
            for begin, end, name in reversed(matches[1:]):
                if name == guarded:
                    del lines[begin:end]
            new = guard_block(" " * indent, wanted).splitlines()
            stop = until if placement == "replace" else at
        lines = lines[:at] + new + lines[stop:]
    return "\n".join(lines) + "\n"


def unguarded(text: str, action: str = DEFAULT_ACTION, *, keep: Iterable[str] = ()) -> str | None:
    """`text` with `action`'s guard taken out: what `setup-github --remove` writes.

    The inverse of `rendered` for the lines it owns. Each guard item goes with
    its comment run, an `ignore:` list the removal empties goes too, and every
    other line stays: the rest of the file is the consumer's. A file that is
    exactly `minimal_file(action)` was created by the installer, so it answers
    None, which the caller reads as delete. A guard for a slug in `keep`, one
    another workflow still names, stays (sd:7633).
    """

    keep = tuple(keep)
    if not keep and text in {minimal_file(dependency_name(action, slug)) for slug in ACTION_SLUGS}:
        return None
    for slug in ACTION_SLUGS:
        if slug not in keep:
            text = _dropped(text, dependency_name(action, slug))
    return text


def _dropped(text: str, action: str) -> str:
    """`text` with every copy of one guard taken out; `action` is an action or a whole dependency name."""

    lines = text.splitlines()
    try:
        places = _places(lines, action)
    except GuardError:
        return text
    for placement, at, _until, indent, _action, matches in reversed(places):
        if placement != "replace":
            continue
        key = next(i for i in range(at - 1, -1, -1) if lines[i].strip() == "ignore:")
        # Every copy, last first: a second one left behind still guards a
        # slug the caller meant to lift, or lifts one it meant to keep.
        for begin, end, _name in reversed(matches):
            del lines[begin:end]
        # Comments do not keep the key: a consumer's note can outlive the list.
        following = next((line for line in lines[key + 1:] if line.strip() and not line.lstrip().startswith("#")), "")
        if _indent(following) < indent or not following.lstrip().startswith("- "):
            del lines[key]
    return "\n".join(lines) + "\n"


#: The step after checkout in both workflows the pack lays (sd:1818). The
#: checkout reads `refs/pull/N/head`, which a re-run of an older run resolves
#: to the pull request's newest head while the run still reports on the SHA
#: its event named. The step fails that run rather than let one commit's
#: result stand for another. The SHA reaches the shell through `env:`, never
#: spliced into the script.
HEAD_CHECK_STEP = """\
      - name: The checkout is the head this run reports on
        env:
          HEAD_SHA: ${{ github.event.pull_request.head.sha }}
        run: |
          checked_out="$(git rev-parse HEAD)"
          if [ "$checked_out" != "$HEAD_SHA" ]; then
            echo "::error::checked out $checked_out, but this run reports on $HEAD_SHA; the pull request moved, so run its newest check instead"
            exit 1
          fi
"""


def known_texts(text: str) -> tuple[str, ...]:
    """`text`, a workflow the pack writes now, and the same workflow as written before.

    Before `HEAD_CHECK_STEP`, and under each older slug in `ACTION_SLUGS`.
    A file holding an older text is the pack's own at that pin, so a stamp
    may move it forward and `--remove` may delete it without `--force`.
    """

    texts = (text, text.replace(HEAD_CHECK_STEP, "", 1))
    return texts + tuple(each.replace(f"{ACTIONS_PREFIX}/", f"{slug}/actions/")
                         for slug in ACTION_SLUGS[1:] for each in texts)


def removal(root: pathlib.Path, workflow: pathlib.Path, templates: Any, *, self_install: bool,
            force: bool) -> list[tuple[pathlib.Path, str | None, str]]:
    """What `setup-github --remove` changes: (path, new text or None to delete, report line).

    Text in, a plan out; the installer does the writing. `templates(pin)` is
    every text the installer has written at `pin`, so a workflow the repository
    edited beyond its pin needs `force`, as replacing one does.
    The guard stays while another workflow still names review-route, because
    Dependabot would bump that pin the day the guard went. Any mention counts,
    quoted or not: keeping a guard costs nothing, and lifting a needed one does.
    A guard it would lift that differs from the pack's text needs `force`.
    """

    target = root / workflow
    current = target.read_text(encoding="utf-8") if target.is_file() else None
    pin = None if self_install or current is None else read_pin(current)
    if current is not None and current not in templates(pin) and not force:
        raise GuardError(f"{workflow} differs from the template beyond its pin; rerun with --force to remove it")
    verdict = "remove" if current is not None else "absent"
    plan: list[tuple[pathlib.Path, str | None, str]] = [(target, None, f"{verdict} {workflow}")]
    dependabot = root / DEPENDABOT_RELATIVE_PATH
    before = dependabot.read_text(encoding="utf-8") if dependabot.is_file() else None
    others = sibling_workflows(root, workflow)
    kept = pinned_slugs(others.values())
    pinned = [rel for rel, text in others.items() if pinned_slugs([text])]
    _refuse_lifting(before, kept, force=force)
    after = None if before is None else unguarded(before, keep=kept)
    if before is None:
        plan.append((dependabot, None, f"absent {DEPENDABOT_RELATIVE_PATH}"))
    elif pinned and after == before:
        names = ", ".join(dependency_name(DEFAULT_ACTION, slug) for slug in kept)
        plan.append((dependabot, before, f"kept {DEPENDABOT_RELATIVE_PATH} ({', '.join(pinned)} still pins {names})"))
    else:
        verb = "remove" if after is None else "unguard" if after != before else "same"
        plan.append((dependabot, after, f"{verb} {DEPENDABOT_RELATIVE_PATH}"))
    return plan


def _refuse_lifting(before: str | None, kept: tuple[str, ...], *, force: bool) -> None:
    """Refuse, without `force`, to lift a reworded review-route guard no sibling keeps.

    A reworded guard is the repository's edit, as a reworded workflow is, so
    lifting it needs `force` too. Every copy under each slug is read (sd:7633).
    """

    lifted = [name for name in differing(before, DEFAULT_ACTION) if _named(name)[1] not in kept]
    if lifted and not force:
        raise GuardError(f"{DEPENDABOT_RELATIVE_PATH} carries a guard for {', '.join(lifted)} that differs from "
                         "what the pack writes; rerun with --force to remove it")


def report_drift(root: pathlib.Path, expected: Mapping[pathlib.Path, str], stream: TextIO) -> int:
    """One line per file, `same <path>` or `DIFFERS <path>` plus a unified diff.

    `DIFFERS` is the word `machine-setup.sh status` greps for in the system
    repository, so a fleet sweep can count drift without parsing the diff.
    Exit 1 on any difference, 0 otherwise; nothing is written.
    """

    differs = 0
    for relative, text in expected.items():
        path = root / relative
        tracked = path.read_text(encoding="utf-8") if path.is_file() else ""
        if tracked == text:
            stream.write(f"same {relative}\n")
            continue
        differs += 1
        stream.write(f"DIFFERS {relative}\n")
        for line in difflib.unified_diff(
            tracked.splitlines(keepends=True),
            text.splitlines(keepends=True),
            fromfile=f"{relative} (tracked)",
            tofile=f"{relative} (this build)",
        ):
            # A last line with no newline gets the marker `diff` writes, or
            # the next diff line -- or the next file's verdict -- joins it.
            stream.write(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return 1 if differs else 0


def report_mode(root: pathlib.Path, workflow: pathlib.Path, repo_mode: str, demotion: Any,
                stream: TextIO) -> int | None:
    """`--check`'s mode guard: an exit code, or None when the template is compared.

    Only a mode the operator wrote marks a tracked lane for removal. A remote
    that lowers a written `full`, or that could not be asked at all, says what
    this run may install, not whether the committed lane should exist: the
    template is still compared, and the demotion is printed beside it.
    """

    if demotion is None:
        if repo_mode in LANE_MODES:
            return None
        return report_unwanted(root, workflow, f"{repo_mode} mode carries no routing lane",
                               f"this repository is in {repo_mode} mode; only a full- or minimal-mode repository "
                               "carries the routing lane", stream)
    stream.write(f"note: this run resolves to {repo_mode} mode ({demotion.reason}); "
                 "compared against the full-mode template\n")
    return None


def report_unwanted(root: pathlib.Path, workflow: pathlib.Path, absent: str, why: str, stream: TextIO) -> int:
    """`setup-github --check` where no lane may exist.

    That is outside full mode (sd:1285), or under `repo.ci = local` (sd:1843).

    With no template to converge on, a tracked workflow is not `DIFFERS` --
    that is drift `--force` cannot fix -- but `REMOVE`, exit 1, naming the
    verb that removes it. Passing silently would hide a lane that must not
    exist, or one that never runs. Absence is the target: exit 0.
    """

    if not (root / workflow).is_file():
        stream.write(f"absent {workflow} ({absent})\n")
        return 0
    stream.write(f"REMOVE {workflow}\n"
                 f"  {why}; remove the workflow and its guard with `sd-review setup-github --remove`\n")
    return 1


def ci_local_skip(root: pathlib.Path, workflow: pathlib.Path | None = None) -> str | None:
    """Why a workflow installer lays nothing in `root`, or None when it may.

    A repository whose `repo.ci` row says `local` runs no GitHub Actions
    (sd:1843): `sd-ship merge` runs `sd-check` at the head and posts
    `sd/local-gate` instead. `sd_lib.ci_mode` answers `github` on any doubt,
    so an unread row installs as before. Given `workflow`, a tracked one is
    named with the verb that removes it.
    """
    import sd_lib  # noqa: PLC0415 - kept out of this module's import-time surface

    if sd_lib.ci_mode(root) != "local":
        return None
    reason = (f"skipped: repo.ci is local for {root}, so no GitHub workflow is laid; sd-ship merge runs "
              f"sd-check at the exact head and posts the {sd_lib.LOCAL_GATE_CONTEXT} status instead")
    if workflow is not None and (root / workflow).is_file():
        reason += f"; {workflow} is still tracked and never runs: remove it with `sd-review setup-github --remove`"
    return reason
