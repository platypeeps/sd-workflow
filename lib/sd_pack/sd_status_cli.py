"""Read-only status for the repository enclosing cwd (R10-D6).

No repo-path argument or fleet walk; the dashboard owns cross-repository views.
No repository, state-directory or cache writes. Derive from files, Git and GitHub.

The sections, under the `pack` banner naming the checkout these tools came from; SKILL.md has their output order:
  abnormalities  every abnormal class, fired or clear or unchecked
  pending        actionable rows by rank, capped, with the denominator
  next           the top-ranked row and its suggestion
  views          `sd today`'s sections for this repository and its companions
  operations     open report findings that name this machine, and the gate line, in every repository
  open threads   a count per source, then the exclusions
  work           counted docs/work status from frontmatter or the authoritative row;
                 flag stale status lines and done rows without closing evidence
  contributions  the shared contribution projection for this repo
  prs            open pull requests through the sd-pr-state code path
  lane           this repo's merge-lane queue: each item's newest unmerged entry
  setup          mode and detected check entrypoints
  issues         indexed issues for this repository
  jira           the operator's Jira rows from the shared database, every repository
  protection     actual enforcement gaps and both r7 merge-settings flags
  handoff        this directory's pending packet, never consumed
  backends       the registry's review lanes plus copilot, by name and state only

Open-row closing contradictions require trailers reachable from local or remote default refs.
Enforcing GitHub branch protection is merge authority; mere presence is insufficient.
Report each missing enforcement condition, including admin exemptions and non-strict checks.
Repository acknowledgements in the repo row's status declaration match observed facts, not gap IDs.
Changed protection invalidates them; load_acknowledgements holds incident and deletion criteria.

Exit 0 includes reported gaps. Exit 2 indicates invocation or configuration faults, explained without a traceback.
"""

from __future__ import annotations

import argparse
import datetime
import functools
import hashlib
import importlib.machinery
import importlib.util
import itertools
import json
import os
import pathlib
import re
import shlex
import shutil
import sys
from typing import Any, NamedTuple, TextIO

#: Read-only means read-only, and importing a sibling module would otherwise
#: leave a `bin/__pycache__` behind. Set before the first sibling import.
sys.dont_write_bytecode = True

#: The checkout's `bin/`: `sd-handoff` loads from there, and the banner names its checkout.
_BIN = pathlib.Path(__file__).resolve().parents[2] / "bin"

# Loaded by its path, as a test does, it finds its sibling modules too.
if str(pathlib.Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import sd_lib  # noqa: E402
import sd_pr_state_cli as pr_state  # noqa: E402
import sd_protection  # noqa: E402
import sd_registry  # noqa: E402
import sd_workflow_files  # noqa: E402

# Nothing here imports from `dashboard/`. The issues section used to fall
# back to that package's index reader, guarded so a copy of `bin/` alone --
# which the read-only suite deliberately runs -- still reported rather than
# crashed; sd:719 step 4 retired the index, and the shared database `sd_lib`
# resolves is the section's only source.

#: Bumped to 2 when `protection.accepted` arrived. Not merely additive: a
#: finding the repository has accepted leaves `protection.gaps` for the new
#: list, so a consumer counting gaps sees a smaller number for the same branch.
#: That is the intended meaning -- an accepted finding is not an open one --
#: but it is a semantic change to an existing key, which is what a version is
#: for.
SCHEMA_VERSION = 3


def _sibling(name: str, module_name: str) -> Any:
    """Import a sibling tool in `bin/` that has no `.py` suffix.

    The alternative is copying its logic, and two copies of "is this PR
    mergeable" drift the first time one of them is fixed. `sd-handoff` is a
    module of definitions with a `__main__` guard, so importing it runs
    nothing.
    """
    path = _BIN / name
    loader = importlib.machinery.SourceFileLoader(module_name, str(path))
    spec = importlib.util.spec_from_file_location(module_name, str(path), loader=loader)
    if spec is None:  # pragma: no cover - a bin/ layout this broken cannot run
        raise sd_lib.ConfigError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    loader.exec_module(module)
    return module


handoff = _sibling("sd-handoff", "sd_handoff")


class UsageError(Exception):
    """An invocation fault: exit 2, one sentence, never a traceback."""


# --------------------------------------------------------------------------
# 1. Pack banner
# --------------------------------------------------------------------------


def pack_banner() -> dict[str, Any]:
    """Which checkout these tools were executed from, and where it stands.

    Worth a line of its own because the commonest confusing status report is a
    correct report produced by the wrong copy of the tools.
    """
    root = _BIN.parent
    return {
        "root": str(root),
        "branch": sd_lib.git_output(["rev-parse", "--abbrev-ref", "HEAD"], root),
        "head": sd_lib.git_output(["rev-parse", "--short", "HEAD"], root),
        # `--no-optional-locks` because a plain `git status` refreshes the
        # index on disk, and a read-only tool does not get to write the index.
        "dirty": bool(sd_lib.git_output(["--no-optional-locks", "status", "--porcelain"], root)),
    }


# --------------------------------------------------------------------------
# 2. Work items
# --------------------------------------------------------------------------


def work_section(root: pathlib.Path) -> dict[str, Any]:
    items = sd_lib.work_items(root)
    counts: dict[str, int] = {}
    listed = []
    for item in items:
        counts[item.status] = counts.get(item.status, 0) + 1
        listed.append(
            {
                "slug": item.slug,
                "path": str(item.path.relative_to(root)),
                "title": item.title,
                "status": item.status,
                "created": item.created,
                # What the database last recorded against this item, empty on
                # a checkout without one. Half of what ages it -- see
                # `_idle_days`, which is the only reader.
                "activity": item.activity,
                "branch": item.branch,
                "archived": item.archived,
                "inconsistencies": list(item.inconsistencies),
            }
        )
    active = [entry for entry in listed if not entry["archived"]]
    return {
        "total": len(listed),
        "active": len(active),
        "counts": counts,
        "items": listed,
    }


# --------------------------------------------------------------------------
# 4. Detected setup
# --------------------------------------------------------------------------


def setup_section(root: pathlib.Path) -> dict[str, Any]:
    # sd:789, criterion 11 of sd:10. A demotion keeps new planning artifacts
    # out of the shared tree and can do nothing about the ones already there,
    # which are the operator's to move -- so the report names them, and only
    # while the mode is `guest`, where they are a thing to act on rather than
    # the ordinary contents of a `full` repository.
    lowered: sd_lib.RemoteAnswer | None = None
    try:
        resolved, lowered = sd_lib.mode_answer(root)
        mode_error = ""
    except sd_lib.ConfigError as error:
        resolved, mode_error = sd_lib.DEFAULT_MODE, str(error)
    try:
        detection = sd_lib.detect_entrypoints(root)
        detect_error = ""
    except sd_lib.ConfigError as error:
        detection = sd_lib.Detection(None, None, {}, str(error))
        detect_error = str(error)
    return {
        "mode": resolved,
        "mode_error": mode_error,
        "demoted": lowered.reason if lowered is not None else "",
        "shared_tree": list(sd_lib.shared_tree_artifacts(root)) if resolved == "guest" else [],
        "source": detection.source,
        "origin": str(detection.origin) if detection.origin else None,
        "detected": detection.reason,
        "entrypoints": {name: list(argv) for name, argv in detection.commands.items()},
        "error": detect_error,
    }


# --------------------------------------------------------------------------
# 5. Protection -- the enforcement state, gap by gap
# --------------------------------------------------------------------------

# The minimal YAML reader and the acknowledgement loader live in `sd_lib`
# since sd:1110: `sd-ship merge` reads the same workflow triggers and the
# same `status` declaration from the repo row (sd:5109), and two readers of one
# source is the drift this pack refuses. The private names stay bound here so
# section 5 reads as it did; each is the `sd_lib` definition, not a copy.
_KEY_RE = sd_workflow_files.YAML_KEY_RE
_ITEM_RE = sd_workflow_files.YAML_ITEM_RE
PR_TRIGGERS = sd_workflow_files.PR_TRIGGERS
_scalar = sd_workflow_files.yaml_scalar
_indent = sd_workflow_files.yaml_indent
_significant = sd_workflow_files.yaml_lines
_children = sd_workflow_files.yaml_children
_entries = sd_workflow_files.yaml_entries
_field = sd_workflow_files.yaml_field
_sub = sd_workflow_files.yaml_sub
_inline_list = sd_workflow_files.yaml_inline_list
_sequence = sd_workflow_files.yaml_sequence
_triggers = sd_workflow_files.workflow_triggers


def _mappings(lines: list[str]) -> list[dict[str, str]]:
    """A `- key: value` block list, each entry keeping its key order."""
    if not lines:
        return []
    base = _indent(lines[0])
    found: list[dict[str, str]] = []
    for line in lines:
        item = _ITEM_RE.match(line)
        if item and _indent(line) == base:
            current: dict[str, str] = {}
            found.append(current)
            inner = _KEY_RE.match(item.group("rest"))
            if inner:
                current[sd_workflow_files.yaml_key(inner)] = _scalar(inner.group("value"))
            continue
        if not found or _indent(line) <= base:
            continue
        match = _KEY_RE.match(line)
        if match:
            found[-1][sd_workflow_files.yaml_key(match)] = _scalar(match.group("value"))
    return found


def _matrix_names(matrix: list[str]) -> tuple[list[str], bool]:
    """Matrix suffixes as GitHub renders them, and whether that is approximate.

    Plain axes cross-multiply in declaration order; an `include:`-only matrix
    names one check per entry, in that entry's key order. A matrix with both is
    where GitHub's merge rules stop being reproducible from the file alone, so
    that case is answered *and flagged* rather than quietly guessed.
    """
    axes: dict[str, list[str]] = {}
    includes: list[dict[str, str]] = []
    for offset, key, inline in _entries(matrix):
        if key == "exclude":
            continue
        if key == "include":
            includes = _mappings(_children(matrix, offset))
            continue
        values = _sequence(_children(matrix, offset), inline)
        if values:
            axes[key] = values
    if axes:
        combos = [tuple(values) for values in itertools.product(*axes.values())]
        approximate = bool(includes)
    else:
        combos = [tuple(entry.values()) for entry in includes if entry]
        approximate = False
    return [", ".join(combo) for combo in combos if combo], approximate


#: A name expression this reader resolves: `${{ matrix.<key> }}` and nothing
#: else. Any other context -- `github`, `inputs`, a function call -- is the
#: runner's, and a name carrying one stays the note it always was.
_MATRIX_REF_RE = re.compile(r"\$\{\{\s*matrix\.([A-Za-z_][A-Za-z0-9_\-]*)\s*\}\}")

#: An unquoted scalar GitHub renders as written: a plain word, an integer
#: without a leading zero, or a decimal already in its shortest spelling.
#: `3.10` renders `3.1`, `True` renders `true`, `~` renders empty -- each is
#: YAML typing a value, and a name built from the text would be a check
#: nobody reports, so those are left unresolved.
_LITERAL_WORD_RE = re.compile(r"^(?:[A-Za-z][A-Za-z0-9_.\-]*|0|[1-9][0-9]*)$")
_FLOAT_RE = re.compile(r"^[0-9]+\.[0-9]+$")
_TYPED_WORDS = frozenset({"true", "false", "null", "yes", "no", "on", "off", "inf", "nan"})


def _literal(text: str) -> str | None:
    """A matrix value exactly as GitHub renders it, or `None` when unsure."""
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        inner = text[1:-1]
        return None if "\\" in inner or "${{" in inner or text[0] in inner else inner
    if _FLOAT_RE.match(text):
        return text if repr(float(text)) == text else None
    if not _LITERAL_WORD_RE.match(text) or text.lower() in _TYPED_WORDS:
        return None
    return text


def _literal_axis(lines: list[str], inline: str) -> list[str] | None:
    """One axis as a list of literal scalars, or `None` for anything else."""
    text = inline.strip()
    if text:
        if not (text.startswith("[") and text.endswith("]")) or lines:
            return None
        raw = [part for part in text[1:-1].split(",") if part.strip()]
    else:
        base = _indent(lines[0]) if lines else 0
        items = [_ITEM_RE.match(line) for line in lines]
        if any(item is None or _indent(line) != base for item, line in zip(items, lines, strict=True)):
            return None
        raw = [item.group("rest") for item in items if item]
    values = [_literal(part) for part in raw]
    return None if not values or None in values else [str(value) for value in values]


def _literal_mappings(lines: list[str], inline: str) -> list[dict[str, str]] | None:
    """An `include:`/`exclude:` list of flat `key: literal` entries, or `None`."""
    if inline.strip() or not lines:
        return None
    base = _indent(lines[0])
    found: list[dict[str, str]] = []
    column = 0
    for line in lines:
        item = _ITEM_RE.match(line)
        if item and _indent(line) == base:
            found.append({})
            column = item.start("rest")
            rest = item.group("rest")
        elif found and _indent(line) == column:
            rest = line.strip()
        else:
            return None
        match = _KEY_RE.match(rest)
        value = _literal(match.group("value")) if match else None
        if match is None or value is None:
            return None
        found[-1][sd_workflow_files.yaml_key(match)] = value
    return found


def _matrix_combinations(matrix: list[str]) -> list[dict[str, str]] | None:
    """Every combination a static matrix runs, or `None` if it is not static.

    Axes cross-multiply, `exclude:` removes each combination that matches all
    of an entry's pairs, and `include:` then runs GitHub's documented merge
    (`_merge_includes`). A matrix built from an expression, an axis of mappings, or a value YAML
    would retype answers `None`, and the caller keeps its note.
    """
    axes: dict[str, list[str]] = {}
    includes: list[dict[str, str]] = []
    excludes: list[dict[str, str]] = []
    entries = _entries(matrix)
    if len(entries) != sum(1 for line in matrix if _indent(line) == _indent(matrix[0])):
        return None
    for offset, key, inline in entries:
        children = _children(matrix, offset)
        if key in ("include", "exclude"):
            listed = _literal_mappings(children, inline)
            if listed is None:
                return None
            (includes if key == "include" else excludes).extend(listed)
            continue
        values = _literal_axis(children, inline)
        if values is None:
            return None
        axes[key] = values
    originals = [dict(zip(axes, combo, strict=True)) for combo in itertools.product(*axes.values())] if axes else []
    originals = [
        combo for combo in originals
        if not any(all(combo.get(k) == v for k, v in entry.items()) for entry in excludes)
    ]
    return _merge_includes(originals, includes)


def _merge_includes(originals: list[dict[str, str]], includes: list[dict[str, str]]) -> list[dict[str, str]]:
    """GitHub's `include:` merge over the combinations `exclude:` left.

    Only an original combination can take an entry, and only when none of
    its axis values would change; a value an earlier entry added may be
    overwritten. An entry no original takes is a combination of its own.
    """
    combos = [dict(combo) for combo in originals]
    for entry in includes:
        joined = False
        for index, original in enumerate(originals):
            if all(original[k] == v for k, v in entry.items() if k in original):
                combos[index].update(entry)
                joined = True
        if not joined:
            combos.append(dict(entry))
    return combos


def _interpolated_names(display: str, matrix: list[str]) -> list[str] | None:
    """`display` resolved once per combination when it reads only `matrix.*`.

    GitHub appends no `(values)` suffix to a name that interpolates the
    matrix, so each combination names exactly one check: a managed repository's
    `system-native (${{ matrix.leg }})` reports `system-native (shared)` and
    three more, and nothing else (sd:1420). `None` when any expression is not
    a matrix reference, the matrix is not static, or a combination lacks a
    key the name reads -- GitHub renders that empty, and guessing it is the
    wrong answer this reader refuses to print.
    """
    if not matrix or "${{" in _MATRIX_REF_RE.sub("", display):
        return None
    combos = _matrix_combinations(matrix)
    keys = set(_MATRIX_REF_RE.findall(display))
    if not combos or any(not keys <= combo.keys() for combo in combos):
        return None
    # `split` on the one capture group alternates text and key: odd parts are keys.
    parts = _MATRIX_REF_RE.split(display)
    names = ["".join(combo[part] if index % 2 else part for index, part in enumerate(parts)) for combo in combos]
    return list(dict.fromkeys(names))


def workflow_checks(root: pathlib.Path) -> tuple[set[str], list[str]]:
    """The check names `.github/workflows/**` produces on a pull request."""
    directory = root / ".github" / "workflows"
    produced: set[str] = set()
    notes: list[str] = []
    if not directory.is_dir():
        return produced, ["no .github/workflows directory, so this repo produces no checks"]
    paths = sorted(
        path
        for path in directory.iterdir()
        if path.is_file() and path.suffix in (".yml", ".yaml")
    )
    for path in paths:
        try:
            lines = _significant(path.read_text(encoding="utf-8", errors="replace"))
        except OSError as error:
            notes.append(f"{path.name}: unreadable ({error})")
            continue
        triggers = _triggers(lines)
        if triggers and not triggers & set(PR_TRIGGERS):
            continue
        for job_id, body in _jobs(lines):
            _job_names(path.name, job_id, body, produced, notes)
    return produced, notes


def _jobs(lines: list[str]) -> list[tuple[str, list[str]]]:
    for offset, key, _ in _entries(lines):
        if key == "jobs":
            block = _children(lines, offset)
            return [
                (name, _children(block, index)) for index, name, _ in _entries(block)
            ]
    return []


#: The whole `if:` expression, with the `${{ }}` wrapper and any trailing
#: comment peeled off. Non-greedy so `}}` inside the expression cannot end it
#: early -- there is no such expression in a condition this reader accepts, and
#: one that appeared would simply fail to match and be flagged.
_EXPRESSION_RE = re.compile(r"^\$\{\{(?P<expr>.*?)\}\}\s*(?:#.*)?$")

#: Job-level conditions that guarantee the job still reports. Both run it when
#: the jobs it `needs` were skipped or failed, which is the state the note
#: below warns about -- so these two are the opposite of the defect, not an
#: instance of it. They are compared whole: `always() && github.ref == ...` is
#: skippable on its right operand and must stay flagged.
REPORTING_CONDITIONS = ("always()", "!cancelled()")


def _reports_regardless(condition: str) -> bool:
    """Whether a job-level `if:` still reports when its `needs` do not run.

    **Incident.** This note used to fire on the presence of `if:` alone,
    without reading a character of the expression. Measured on 2026-09-12
    across the five repositories whose required context is `CI Result` --
    every one writes that gate as `${{ !cancelled() }}`, so every one was told
    its required context could hang forever, and not one of them can. The
    consequence was not cosmetic: the note is read as evidence, and the
    evidence argued for deleting a branch protection that worked.

    So the expression is read far enough to tell the two apart, and no
    further. A condition is cleared only when it is exactly one of
    `REPORTING_CONDITIONS`; anything compound, anything conditioned on the
    event or the ref, and anything this cannot parse stays flagged. Erring
    towards the note is the safe direction here -- a false flag costs a reader
    a minute, and a missed one costs a pull request that never merges.

    Spelling must not decide it. GitHub accepts a bare expression as well as a
    `${{ }}` one, resolves function names case-insensitively, and lets the
    author quote the value, space the `!` out, or trail a comment after it, so
    all of those reduce to the same answer here.
    """
    text = _scalar(condition)
    match = _EXPRESSION_RE.match(text)
    if match:
        text = match.group("expr")
    return "".join(text.split()).lower() in REPORTING_CONDITIONS


def _job_names(
    filename: str, job_id: str, body: list[str], produced: set[str], notes: list[str]
) -> None:
    if _field(body, "uses") is not None:
        notes.append(
            f"{filename}: job {job_id} calls a reusable workflow; "
            "its check names live in the called file and are not derived here"
        )
        return
    display = _scalar(_field(body, "name") or "") or job_id
    matrix = _sub(_sub(body, "strategy"), "matrix")
    interpolated = _interpolated_names(display, matrix) if "${{" in display else None
    suffixes, approximate = _matrix_names(matrix) if matrix and interpolated is None else ([], False)
    if approximate:
        notes.append(
            f"{filename}: job {job_id} mixes matrix axes with include:, "
            "so its derived names are approximate"
        )
    names = interpolated or [f"{display} ({suffix})" for suffix in suffixes] or [display]
    if any("${{" in name for name in names):
        notes.append(
            f"{filename}: job {job_id} names contain a ${{{{ }}}} expression "
            "that only the runner can resolve"
        )
        return
    condition = _field(body, "if")
    if condition is not None and not _reports_regardless(condition):
        notes.append(
            f"{filename}: job {job_id} is conditional (if: {_scalar(condition)}); a "
            "required context it does not report stays pending forever"
        )
    produced.update(names)


ACKNOWLEDGEMENT_SOURCE = sd_workflow_files.ACKNOWLEDGEMENT_SOURCE
ACKNOWLEDGED_FACTS = sd_workflow_files.ACKNOWLEDGED_FACTS
ACKNOWLEDGEABLE_GAPS = sd_workflow_files.ACKNOWLEDGEABLE_GAPS
load_acknowledgements = sd_workflow_files.load_acknowledgements
_entry_problems = sd_workflow_files.acknowledgement_problems


def _gap(gap_id: str, text: str) -> dict[str, str]:
    """One finding, named from `ACKNOWLEDGEABLE_GAPS`.

    Every producer builds its findings through here so that the vocabulary the
    loader validates against and the ids the report actually emits are one
    list rather than two that agree today. An id outside the tuple is a
    mistake in this file -- nothing a repository or a user can write reaches
    this argument -- so it raises where a test sees it, rather than printing a
    finding no acknowledgement could name.
    """
    if gap_id not in ACKNOWLEDGEABLE_GAPS:
        raise AssertionError(
            f"{gap_id!r} is not in ACKNOWLEDGEABLE_GAPS, so no acknowledgement could "
            f"ever name it; known ids are {', '.join(ACKNOWLEDGEABLE_GAPS)}"
        )
    return {"id": gap_id, "gap": text}


def _observed_state(protection: dict[str, Any] | None) -> dict[str, Any]:
    """The facts an acknowledgement pins: `sd_protection.observed_state`,
    which `sd-ship merge` reads too, so both match an entry the same way."""
    return sd_protection.observed_state(protection)


def _apply_acknowledgements(
    gaps: list[dict[str, str]],
    observed: dict[str, Any],
    acknowledgements: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split findings into the ones still open and the ones already decided.

    A gap is accepted only when an entry names its id *and* every fact that
    entry pins equals the live one. An entry that names the id and no longer
    matches does not suppress anything -- the gap prints, carrying a line that
    says an acknowledgement exists and has stopped applying. That is the case
    worth having: the review object vanishing, the count moving, or
    `enforce_admins` being turned off all reach the reader as gaps.
    """
    still_open: list[dict[str, Any]] = []
    accepted: list[dict[str, Any]] = []
    for gap in gaps:
        candidates = [entry for entry in acknowledgements if entry["id"] == gap["id"]]
        # A gap whose own fact is unknown is accepted by no entry, whatever
        # it pins: what nobody could see is not what the entry decided (sd:2755).
        unknown = gap["id"] in observed and observed[gap["id"]] is None
        matched = None if unknown else next(
            (
                entry
                for entry in candidates
                if all(observed.get(fact) == value for fact, value in entry["state"].items())
            ),
            None,
        )
        if matched is not None:
            accepted.append(dict(matched, gap=gap["gap"]))
            continue
        row: dict[str, Any] = dict(gap)
        if candidates:
            drift = [
                f"{fact} acknowledged {value!r}, observed {observed.get(fact)!r}"
                for entry in candidates
                for fact, value in sorted(entry["state"].items())
                if observed.get(fact) != value
            ] + ([f"{gap['id']} is unknown, which no acknowledgement accepts"] if unknown else [])
            row["acknowledgement_stale"] = (
                f"an acknowledgement recorded {candidates[0]['since']} no longer matches "
                f"the live protection state: {'; '.join(drift)}"
            )
        still_open.append(row)
    return still_open, accepted


def _protection_gaps(
    protection: dict[str, Any], default_branch: str, produced: set[str], notes: list[str],
    local: bool = False,
) -> tuple[list[dict[str, str]], dict[str, Any]]:
    gaps: list[dict[str, str]] = []
    checks = protection.get("required_status_checks") or {}
    reviews = protection.get("required_pull_request_reviews")
    admins = protection.get("enforce_admins") or {}

    admin_gaps, bypass = _admin_gaps(protection, default_branch)
    gaps.extend(admin_gaps)
    if not isinstance(checks, dict) or not checks:
        gaps.append(
            _gap(
                "required_checks",
                f"no required status checks on {default_branch}: a red PR still merges",
            )
        )
        contexts: list[str] = []
    else:
        contexts = [str(name) for name in checks.get("contexts") or []]
        if not checks.get("strict"):
            gaps.append(
                _gap(
                    "strict",
                    "required checks are not strict: a green check run against a "
                    "stale base still merges, so main can go red on a merge that "
                    "was never tested against it",
                )
            )
    missing = sorted(set(contexts) - produced)
    extra = sorted(produced - set(contexts))
    if missing:
        gaps.append(
            _gap(
                "required_not_produced",
                "required contexts no workflow in this repo produces: "
                + ", ".join(missing)
                + " -- each one blocks every PR until an external app reports it",
            )
        )
    if extra:
        gaps.append(
            _gap(
                "produced_not_required",
                "checks this repo runs but does not require: "
                + ", ".join(extra)
                + " -- they can go red without blocking a merge",
            )
        )
    if not isinstance(reviews, dict):
        gaps.append(
            _gap("reviews", f"no pull-request review is required on {default_branch}")
        )
        approvals = 0
    else:
        approvals = int(reviews.get("required_approving_review_count") or 0)
        if approvals < 1:
            # "Gates nothing" is what this said, and it was wrong in the
            # direction that matters. The `required_pull_request_reviews`
            # object is what requires a pull request at all: delete it to
            # silence this row and the branch to which nobody can push
            # directly becomes one to which anybody can, which is the branch
            # above reporting `no pull-request review is required` -- a worse
            # state than the one being described. What asks for nothing is the
            # approval count, not the requirement.
            gaps.append(
                _gap(
                    "reviews",
                    "a pull request is required but no approving review is: "
                    "0 approvals, so one with "
                    + ("a green gate" if local else "green CI") + " self-merges",
                )
            )
    detail = {
        "enforce_admins": bool(admins.get("enabled")) if isinstance(admins, dict) else False,
        "bypass": bypass,
        "admin_bypass": sd_protection.bypass_words(protection, True),
        "strict": bool(checks.get("strict")) if isinstance(checks, dict) else False,
        "required_contexts": sorted(contexts),
        "produced_contexts": sorted(produced),
        "required_not_produced": missing,
        "produced_not_required": extra,
        "required_approving_review_count": approvals,
        "workflow_notes": notes,
    }
    return gaps, detail


def _admin_gaps(protection: dict[str, Any], default_branch: str) -> tuple[list[dict[str, str]], list[str]]:
    """The `enforce_admins` and `bypass` findings, and the bypass list the
    detail carries: the one decision of `_protection_gaps` with more than
    two answers, kept out of it so that function stays under the ceiling."""
    gaps: list[dict[str, str]] = []
    enabled = sd_protection.admins_enforced(protection)
    if enabled is None:
        # Unknown, reported as not enforced and never as enforced, for one
        # of two reasons, each named: a ruleset whose `bypass_actors` GitHub
        # withheld (it shows that list only to a caller who can edit the
        # ruleset), or a `RepositoryRole` bypass, whose numeric id nothing
        # here resolves to admin or not -- so neither "exempts the admins"
        # nor "administrators stay subject" is said of it (sd:1327 review).
        gaps.append(_gap("enforce_admins", sd_protection.unknown_admins_words(protection, default_branch)))
    elif not enabled and protection.get("source") == sd_protection.COMBINED_SOURCE:
        # Per rule: which rules no source binds the administrators on, and
        # which ones a source still does (sd:1419, Q1).
        gaps.append(_gap("enforce_admins", sd_protection.combined_admins_words(protection, default_branch)))
    elif not enabled and protection.get("source") == sd_protection.RULESET_SOURCE:
        # Per ruleset, with the rules each bypass reaches, and which
        # rulesets still bind the administrators: GitHub layers rulesets,
        # and "every rule below" was said of a branch whose checks ruleset
        # nobody bypassed (Codex on #521).
        gaps.append(_gap("enforce_admins", sd_protection.exempt_admins_words(protection, default_branch)))
    elif not enabled:
        gaps.append(
            _gap(
                "enforce_admins",
                f"enforce_admins is off on {default_branch}: every rule below stops "
                "collaborators and exempts the admins who do the merging. "
                "Protection that exempts admins is prose, not authority.",
            )
        )
    bypass = sd_protection.bypass_words(protection)
    if bypass:
        # A bypass that does not reach administrators is not their
        # exemption: a ruleset one app or team can walk past leaves every
        # admin subject to every rule, and folding it into `enforce_admins`
        # printed "exempts the admins who do the merging" on a repository
        # where they are not (Codex on #1140). Its own finding, naming the
        # ruleset and the actor, and its own fact to acknowledge.
        subject = "; ".join(sd_protection.scope(entry) for entry in sd_protection.ruleset_states(protection)
                            if entry["admins"] == "enforced")
        gaps.append(
            _gap(
                "bypass",
                f"a ruleset protecting {default_branch} can be bypassed: {'; '.join(bypass)}. "
                "That actor is not subject to the rules in brackets, and a merge it makes "
                "lands past them" + (f"; administrators stay subject to {subject}." if subject else "."),
            )
        )
    return gaps, bypass


def _merge_settings(repo: dict[str, Any]) -> list[dict[str, Any]]:
    """The two r7 merge-settings flags, reported beside the protection gaps.

    They are not branch protection -- they are what the merge button does when
    a human presses it -- but they decide whether a builder's `wip:` subjects
    reach main's history, so they are reported here or nowhere.
    """
    title = str(repo.get("squash_merge_commit_title") or "")
    message = str(repo.get("squash_merge_commit_message") or "")
    flags: list[dict[str, Any]] = [
        {
            "id": "squash_message",
            "value": f"{title or '?'} / {message or '?'}",
            "flagged": title != "PR_TITLE" or message == "COMMIT_MESSAGES",
            "gap": (
                f"squash commits are built from {title or '?'} / {message or '?'}, so "
                "a builder's `wip:` subjects land in main's history when the merge "
                "runs through the web UI; set the title to PR_TITLE and the message to "
                "PR_BODY or BLANK"
            ),
        },
        {
            "id": "rebase_merge",
            "value": "allowed" if repo.get("allow_rebase_merge") else "disallowed",
            "flagged": bool(repo.get("allow_rebase_merge")),
            "gap": (
                "rebase merging is allowed, which replays every branch commit onto main "
                "verbatim -- `wip:` subjects included; disable it and leave squash"
            ),
        },
    ]
    return flags


#: The fleet baseline's two flags (sd:1741), with the ids, values and
#: sentences `sd_db.protection.baseline_flags` writes for the dashboard
#: (sd:1807). Like the merge flags they ride in `merge_settings`, so no
#: acknowledgement reaches them; `GapVocabularyTests` binds them to the system's.
BASELINE_FLAG_IDS = ("protection_source", "required_check")


def _baseline_owners() -> tuple[tuple[str, ...], str]:
    """The owners whose repositories carry the baseline, `sd_fleet.configured_owners`, and why not."""
    import sd_fleet  # noqa: PLC0415 - only the baseline flags read the fleet config

    try:
        return sd_fleet.configured_owners(), ""
    except sd_fleet.FleetRefusal as error:
        return (), str(error)


def _baseline_flags(protection: dict[str, Any] | None, owned: bool, classic_present: bool,
                    ci: str | None, ruleset_present: bool | None = None) -> list[dict[str, Any]]:
    """The two baseline flags for an owned repository, else none: another owner's baseline is not the fleet's.

    `protection_source` is raised unless classic protection alone protects the
    branch (sd:5406); `classic_present` says a classic object stood though the
    layered result reads `ruleset`, and `ruleset_present` says an active ruleset
    stood though it reads classic, None when the rules read failed: no evidence
    that none stands. `required_check` is raised unless the baseline check is
    required: `ci`, or `sd/local-gate` under `repo.ci = local`.
    """
    if not owned:
        return []
    classic = sd_protection.CLASSIC_SOURCE
    source = "none" if protection is None else str(protection.get("source") or classic)
    if source == sd_protection.RULESET_SOURCE and classic_present:
        source = f"{sd_protection.RULESET_SOURCE}, beside a classic object"
    elif source == classic and ruleset_present is None:
        source = f"{classic}, rulesets unread"
    elif source == classic and ruleset_present:
        source = f"{classic}, beside a ruleset"
    standard = "the fleet baseline is classic protection and no repository ruleset"
    gap = (f"whether a ruleset stands beside the default branch's classic protection is unknown: "
           f"the rules read failed; {standard}") if source == f"{classic}, rulesets unread" else (
        f"the default branch is protected by {source}, not by classic protection alone; {standard}")
    checks = (protection or {}).get("required_status_checks")
    contexts = [str(name) for name in checks.get("contexts") or []] if isinstance(checks, dict) else []
    check = sd_lib.LOCAL_GATE_CONTEXT if ci == "local" else "ci"
    return [
        {"id": "protection_source", "value": source, "flagged": source != classic, "gap": gap},
        {"id": "required_check", "value": ", ".join(contexts) or "none", "flagged": check not in contexts,
         "gap": (f"`{check}` is not a required check; the fleet baseline requires "
                 f"one aggregate check named `{check}`, and other names may stand beside it")},
    ]


def produced_contexts(root: pathlib.Path) -> tuple[set[str], list[str]]:
    """The contexts this repository produces: its workflows', or the local gate.

    A `repo.ci = local` repository runs no Actions (sd:1843); `sd-ship merge`
    posts `sd/local-gate`, the one context such a repository produces and so
    the one its protection should require.
    """
    produced, notes = workflow_checks(root)
    if sd_lib.ci_mode(root) != "local":
        return produced, notes
    return {sd_lib.LOCAL_GATE_CONTEXT}, [*notes, f"repo.ci is local: {sd_lib.LOCAL_GATE_CONTEXT} "
                                                 "replaces the workflow contexts"]


def protection_section(root: pathlib.Path, gh: dict[str, Any]) -> dict[str, Any]:
    """The branch's protection, its gaps, and its merge-settings and baseline flags."""
    section = _protection_reading(root, gh)
    section["merge_settings"] += _baseline_for(root, str(gh.get("slug") or ""), section)
    return section


def _baseline_for(root: pathlib.Path, slug: str, section: dict[str, Any]) -> list[dict[str, Any]]:
    """The baseline flags, read off a finished section; none while protection is unknown (sd:1807).

    `detail` already carries what `_baseline_flags` reads: the layered
    `source` (absent for classic alone), the required contexts,
    `classic_visibility`, `present` where a classic object stood beside rulesets,
    and `ruleset_rules` or `rules_read_error` from the rules read beside classic.
    A classic read that failed (`unread`) gets none: the system files it as
    unknown, so the dashboard shows no baseline flag either.
    """
    if section["protected"] is None or section["detail"].get("classic_visibility") == "unread":
        return []
    owners, problem = _baseline_owners()
    detail = section["detail"]
    if problem:
        detail.setdefault("workflow_notes", []).append(f"baseline flags not judged: {problem}")
    protection = {"source": detail.get("source"),
                  "required_status_checks": {"contexts": detail.get("required_contexts") or []}}
    return _baseline_flags(protection if section["protected"] else None, slug.split("/")[0].lower() in owners,
                           detail.get("classic_visibility") == "present", sd_lib.ci_mode(root),
                           None if detail.get("rules_read_error") else bool(detail.get("ruleset_rules")))


def _protection_reading(root: pathlib.Path, gh: dict[str, Any]) -> dict[str, Any]:
    produced, notes = produced_contexts(root)
    acknowledgements, problems = load_acknowledgements(root)
    # A declaration that is wrong or unread is itself a finding, reported wherever
    # this section gets to -- including the branches that never reach GitHub.
    # It is a gap and not a note because it fails closed: while it is wrong,
    # nothing is accepted, and the reader should know why.
    #
    # `acknowledgements` is built here rather than through `_gap` and is
    # deliberately absent from ACKNOWLEDGEABLE_GAPS: these rows never reach
    # `_apply_acknowledgements`, because a declaration that accepted its own faults
    # would be a suppression that switches itself on the moment it breaks.
    unreadable: list[dict[str, Any]] = [
        {"id": "acknowledgements", "gap": problem} for problem in problems
    ]
    result: dict[str, Any] = {
        "available": False,
        "reason": gh["reason"] or "",
        "default_branch": None,
        "protected": None,
        "gaps": list(unreadable),
        # `accepted` is a sibling of `gaps`, never a flag inside it. A consumer
        # that counts `gaps` must not start counting a finding the repository
        # has decided to keep, and must not stop counting one it has not.
        "accepted": [],
        "merge_settings": [],
        "detail": {
            "produced_contexts": sorted(produced),
            "workflow_notes": notes,
            "acknowledgement_source": "repo row" if acknowledgements or problems else "none",
        },
    }
    if not gh["available"]:
        return result
    slug = str(gh["slug"])
    repo, error = pr_state.gh_json(["api", f"repos/{slug}"], root)
    if error or not isinstance(repo, dict):
        result["reason"] = error or f"gh api repos/{slug} did not return an object"
        return result
    default_branch = str(repo.get("default_branch") or "main")
    result.update(available=True, reason="", default_branch=default_branch)
    result["merge_settings"] = _merge_settings(repo)
    admin = isinstance(repo.get("permissions"), dict) and repo["permissions"].get("admin") is True

    protection, error = pr_state.gh_json(
        ["api", f"repos/{slug}/branches/{default_branch}/protection"], root
    )
    ruleset_detail: dict[str, Any] = {}
    if isinstance(protection, dict):
        protection, ruleset_detail = _layered(root, slug, default_branch, protection)
    else:
        # 404 is the answer, not an outage: this branch has no *classic*
        # protection. That used to be the whole answer, and on 2026-09-22 it
        # reported example-website's main as unprotected while a ruleset was
        # enforcing four rules on it (sd:1323). Rulesets are GitHub's other
        # mechanism, on their own endpoint, so they are read next through the
        # reader `sd-ship`'s gate shares, and an active ruleset that gates the
        # merge is the protection object from here on. One that gates nothing
        # -- `deletion` and `non_fast_forward` alone -- keeps the finding
        # below, with its rules named in `detail` so the reader can tell the
        # two apart.
        #
        # This branch used to return here, one line before the acknowledgements
        # it had already loaded were applied -- so `unprotected`, the only
        # finding a repository with no protection can ever be told about, was
        # the one finding the acknowledgement file could not accept. The file
        # was read and its path was reported in `detail`, which is precisely
        # what made the omission read as a working feature.
        read = sd_protection.read_rulesets(_gh_fetch(root), f"repos/{slug}", default_branch)
        synthesized = None if read["error"] else sd_protection.synthesize(read["rules"], read["rulesets"])
        # Whose 404 it is decides what it means. GitHub answers 404 `Not
        # Found` on classic protection to a caller without `admin` on the
        # repository whether or not the branch is protected -- measured
        # 2026-09-22 on home-assistant/core and gohugoio/hugo, both protected
        # -- and 404 `Branch not protected` to an admin of a bare branch. So
        # only an admin's 404 is "no protection"; any other is the classic
        # side unseen, reported as unknown with the reason and never as the
        # `unprotected` finding, which would be a verdict on no evidence.
        # And only a 404 is an answer at all: see `_classic_unknown`.
        result["detail"]["classic_visibility"] = (
            "unread" if "(HTTP 404)" not in error else "absent" if admin else "hidden")
        result["detail"]["ruleset_rules"] = sd_protection.rule_types(read["rules"], read["rulesets"])
        if read["error"]:
            result["detail"]["rules_read_error"] = read["error"]
        unknown = "" if synthesized else (_classic_unknown(error, admin, default_branch, slug)
                                          or _rules_unknown(read["error"], default_branch))
        if unknown:
            result.update(protected=None, reason=unknown)
            result["detail"]["read_error"] = error
            return result
        if synthesized is None:
            result["protected"] = False
            still_open, accepted = _apply_acknowledgements(
                [
                    _gap(
                        "unprotected",
                        f"{default_branch} has no branch protection at all: nothing "
                        "that can push is stopped by anything, and no local lane can "
                        "supply the authority the config does not",
                    )
                ],
                _observed_state(None),
                acknowledgements,
            )
            result["gaps"] = unreadable + still_open
            result["accepted"] = accepted
            result["detail"]["read_error"] = error
            return result
        protection = synthesized
        ruleset_detail = {"source": sd_protection.RULESET_SOURCE, "rulesets": synthesized["rulesets"],
                          "classic_visibility": result["detail"]["classic_visibility"]}
    result["protected"] = True
    gaps, detail = _protection_gaps(protection, default_branch, produced, notes, sd_lib.ci_mode(root) == "local")
    gaps = _sole_operator_reviews(root, protection, gaps, detail, result["merge_settings"])
    still_open, accepted = _apply_acknowledgements(
        gaps, _observed_state(protection), acknowledgements
    )
    result["gaps"] = unreadable + still_open
    result["accepted"] = accepted
    detail["acknowledgement_source"] = result["detail"]["acknowledgement_source"]
    detail.update(ruleset_detail)
    result["detail"] = detail
    return result


def _sole_operator_reviews(root: pathlib.Path, protection: dict[str, Any], gaps: list[dict[str, str]],
                           detail: dict[str, Any], merge_settings: list[dict[str, Any]]) -> list[dict[str, str]]:
    """`gaps` less the zero-approvals one when the runner merges (sd:3497).

    One maintainer cannot approve their own pull request, and under
    `repo.runner_merge = auto` the runner merges: zero approvals is the
    setting, reported beside the merge flags, not a gap. A missing review
    requirement stays a gap whatever merges.
    """
    if not (isinstance(protection.get("required_pull_request_reviews"), dict)
            and not detail["required_approving_review_count"] and _runner_merges(root)):
        return gaps
    merge_settings.append({"id": "reviews", "flagged": False, "gap": "",
                           "value": "0 approvals; repo.runner_merge is auto, the runner merges"})
    return [gap for gap in gaps if gap["id"] != "reviews"]


def _runner_merges(root: pathlib.Path) -> bool:
    """Whether `repo.runner_merge` is `auto` here; a read that cannot tell is no."""
    import sd_lane  # noqa: PLC0415 - only this and the lane section read the lane

    try:
        return sd_lane.default_runner_merge(root) == "auto"
    except sd_lane.LaneError:
        return False


def _classic_unknown(error: str, admin: bool, branch: str, slug: str) -> str:
    """Why a classic read that found nothing is not "no protection", or "".

    Only a 404 is an answer. A 403, a 5xx or a transport fault is a read that
    failed; `gh_json` returns all of them the same way, so the status code in
    the sentence is what tells them apart. Before sd:1000 they all took the
    404's branch, and an admin token got `unprotected` on no evidence.
    """
    if "(HTTP 404)" not in error:
        return f"classic protection on {branch} could not be read ({error}), so it is unknown, not absent"
    if not admin:
        return (
            f"classic protection on {branch} is not visible to this token: GitHub "
            f"answers 404 to a caller without admin on {slug} whether or not the branch is "
            "protected, so this 404 is not \"no protection\""
        )
    return ""


def _rules_unknown(error: str, branch: str) -> str:
    """Why rules that could not be read leave protection unknown, or "".

    An admin's classic 404 says only that classic protection is absent; a
    ruleset may still gate the merge. Before sd:1000 a failed rules read fell
    through to `unprotected`, and a standing acknowledgement then moved it to
    `accepted`: a read failure reported as an accepted state.
    """
    if not error:
        return ""
    return f"branch rulesets on {branch} could not be read ({error}), so protection is unknown, not absent"


def _layered(
    root: pathlib.Path, slug: str, default_branch: str, classic: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Classic protection with the branch's rulesets layered onto it.

    Before sd:1419 a classic object was the whole answer and the rulesets
    were read only after a 404, so a ruleset beside classic protection was
    invisible here. They are read beside it now and combined the way GitHub
    layers them, strictest per rule (`sd_protection.combine`). A classic-only
    branch comes back unchanged with no detail added, and one beside a ruleset
    that gates nothing names its rules in `ruleset_rules` (the baseline flag,
    sd:5406); a rules read that fails keeps the classic object and names the
    fault in `rules_read_error`.
    """
    read = sd_protection.read_rulesets(_gh_fetch(root), f"repos/{slug}", default_branch)
    if read["error"]:
        return classic, {"rules_read_error": read["error"]}
    value = sd_protection.combine(classic, read["rules"], read["rulesets"])
    if value is classic:
        rules = sd_protection.rule_types(read["rules"], read["rulesets"])
        return classic, {"ruleset_rules": rules} if rules else {}
    detail: dict[str, Any] = {"source": value["source"], "rulesets": value["rulesets"],
                              "classic_visibility": "present"}
    if value["source"] == sd_protection.COMBINED_SOURCE:
        detail.update(sources=value["sources"], bypass_info=value["bypass_info"],
                      advisory=value["advisory"])
    return value, detail


def _gh_fetch(root: pathlib.Path) -> sd_protection.Fetch:
    """`gh_json` in the `(status, body)` shape `sd_protection` reads.

    `gh_json` folds a non-2xx into one error sentence ending in `(HTTP nnn)`;
    the status is lifted back out so the reader can tell a 404 from a 403,
    and the sentence keeps its wording minus that suffix, which the reader
    puts back.
    """

    def fetch(path: str) -> tuple[int, Any]:
        payload, error = pr_state.gh_json(["api", path], root)
        if not error:
            return 200, payload
        match = re.search(r"^(.*?)\s*\(HTTP (\d{3})\)$", error)
        if match:
            return int(match[2]), {"message": match[1]}
        return 0, {"message": error}

    return fetch


# --------------------------------------------------------------------------
# 6. Resumable handoffs
# --------------------------------------------------------------------------


#: The detail when no packet file exists: an absence, so the report counts 0 packets, not unknown.
NO_PACKET = "no packet written for this directory"


def handoff_section(root: pathlib.Path, environ: dict[str, str]) -> dict[str, Any]:
    """The pending packet for this directory, *read* -- never consumed.

    Consuming is `sd-handoff --show`'s job and only its job: a packet loads
    exactly once, and a status report that ate it would make the restart it
    exists for come up empty. So this opens the file, reads it, and closes it.
    """
    # `root`, not `None`. `resolve_root` falls back to `environ["PWD"]`, so
    # passing nothing made this section answer about whatever directory the
    # environment named rather than about the repository the rest of the
    # report is describing -- the two differ whenever `PWD` is stale or the
    # tool is invoked with a cwd its caller did not export. `root` is
    # already resolved from cwd, so this hands over what was resolved
    # instead of resolving a second time from a weaker source. No argument
    # names the repository, and none is added here: R10-D6 is untouched.
    resolved, _ = handoff.resolve_root(str(root), environ)
    path = handoff.packet_path(resolved, environ)
    packet: dict[str, Any] = {
        "directory": resolved,
        "path": str(path),
        "pending": False,
        "detail": "",
    }
    if not path.is_file():
        packet["detail"] = NO_PACKET
    else:
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            loaded = None
            packet["detail"] = f"packet is unreadable: {error}"
        if isinstance(loaded, dict):
            consumed = loaded.get("consumed")
            packet.update(
                pending=not consumed,
                consumed=consumed,
                created=loaded.get("created"),
                expires=loaded.get("expires"),
                item=loaded.get("item"),
                summary=loaded.get("summary"),
                age=handoff.age_line(loaded),
                detail=(
                    f"consumed at {consumed}" if consumed else "pending; load it with "
                    "`sd-handoff --show`, or /clear and the SessionStart hook takes it"
                ),
            )
    return {"packet": packet}


# --------------------------------------------------------------------------
# 7. Backend availability
# --------------------------------------------------------------------------

#: The one review lane the registry cannot describe. `copilot` is GitHub's own
#: reviewer, asked for through `gh`, so no provider entry names it and nothing
#: enumerates it. Every other name this tuple used to carry is gone: three of
#: them (`antigravity`, `prism`, `gito`) named lanes the pack cannot dispatch,
#: and three real reviewers were missing. A list recited here drifts from the
#: registry silently, so the registry is read instead.
UNREGISTERED = (("copilot", "gh"),)


def _provider_row(provider: Any) -> dict[str, str]:
    """One registry entry as a lane, its command and its state.

    A `url` entry runs no command, so `command` is empty rather than invented:
    this section reports names, never values, and a URL is a value.
    """
    if not provider.enabled:
        # A disabled entry is off; the operator turned it off and a reason says
        # why. It cannot run, which is what `absent` means here.
        return {"backend": provider.name, "command": "", "state": "absent"}
    if provider.kind == "url":
        declared = provider.env[0] if provider.env else ""
        if declared:
            state = "present" if os.environ.get(declared) else "unauthenticated"
        else:
            # An entry declaring no key is callable only when its recipient is
            # this machine. `sd_registry.loopback` is the one parse of that
            # question, and `chat_completion` applies the same rule before it
            # refuses a keyless call.
            state = "present" if sd_registry.loopback(provider) else "unauthenticated"
        return {"backend": provider.name, "command": "", "state": state}
    executable = shlex.split(provider.start)[0] if provider.start else ""
    state = "absent" if not executable or shutil.which(executable) is None else "present"
    if state == "present" and provider.name == "codex":
        # A CLI keeps its own credentials, so a declared variable does not say
        # whether it is signed in. Codex is the one that answers from a local
        # file, which costs nothing to read.
        if not ((sys.modules.get("sd_review") or _sibling("sd-review", "sd_review")).codex_home() / "auth.json").is_file():
            state = "unauthenticated"
    return {"backend": provider.name, "command": executable, "state": state}


def backends_section(root: pathlib.Path) -> list[dict[str, str]]:
    """Which lanes are installed, and where it is cheap to tell, authenticated.

    The lanes come from the provider registry at runtime, so a reviewer added
    to `providers.yaml` appears here without an edit and one removed stops
    being claimed. An unreadable or absent registry reports one `registry`
    row with its reason rather than failing the section (sd:3494);
    `sd-review` reads the pack's own file when the machine has none (sd:15155).

    Deliberately shallow: this asks the filesystem and, for `gh`, the one local
    command that answers without a network call. It is not a substitute for the
    review lane's own preflights, which are the only thing that can say a
    backend will actually run -- and which land with `sd-review` at step 3c.
    Authentication is reported as a state, never as a credential.
    """
    registry, reason = sd_registry.read_or_report(with_database=True)
    found = [_provider_row(provider) for provider in registry.providers.values()]
    if reason:
        found.append({"backend": "registry", "command": "", "state": f"unreadable ({reason})"})
    for name, executable in UNREGISTERED:
        if shutil.which(executable) is None:
            state = "absent"
        else:
            state = "present" if pr_state.gh_authenticated(root) else "unauthenticated"
        found.append({"backend": name, "command": executable, "state": state})
    return found


#: What a missing database asks of the operator; on a satellite the file lives on the hub (sd:3496).
NO_DATABASE_REMEDY = "run `sd db init` on the hub"


def _shared_connection(library: str, *modules: str) -> tuple[Any, str]:
    """A read-only connection to the shared database, or `None` and a reason that names the next step.

    One gate for the three database sections (sd:3496). On a satellite
    `default_path()` is a `HubPath` whose `exists()` asks the hub and raises
    `HubUnreachable` when it is down; that is a reported reason here, never
    a traceback. `modules` are the `sd_db` submodules the caller reads, so a
    copy that will not import them is named too.
    """
    imported = sd_lib.import_sd_db()  # puts the checkout's `lib/` first, before the import (sd:746)
    try:
        import sd_db
        for module in modules:
            importlib.import_module(f"sd_db.{module}")
    except ImportError:  # a `lib/` copy that will not import is named, not called absent
        return None, (imported.problem if imported.provisioned
                      else f"{library} is not installed; run `make setup` in the pack checkout")
    try:
        if not sd_db.default_path().exists():
            return None, f"no shared sd_db database yet; {NO_DATABASE_REMEDY}"
        return sd_db.connect(write=False), ""
    except Exception as error:
        from sd_db.remote import HubUnreachable
        if isinstance(error, HubUnreachable):
            return None, f"{error}; check ~/.config/sd/hub.json and that the hub is up"
        return None, f"shared database unreadable: {error}"


#: A lane entry in one of these states is done with; `sd-ship lane list` keeps it as history.
LANE_SETTLED = ("merged", "cancelled")
#: A lane entry in one of these states stopped short of a merge and waits on the operator.
LANE_FAILED = ("failed", "skipped")
#: What the section shows of an entry; the body and acceptance texts stay in `sd-ship lane list`.
LANE_FIELDS = ("item", "branch", "status", "step", "code", "reason", "held", "expected_head", "breaker")
#: A tripped entry (pack sd:13602) waits on the lead's split or release, as a failed one waits on a retry.
LANE_TRIPPED = "tripped"
#: An item in one of these states is finished; a failed lane entry of it is history, and no lane verb clears one (sd:5062).
ITEM_FINISHED = ("done", "cancelled")


def _lane_history(entry: dict[str, Any], item_status: str | None) -> bool:
    """An entry `sd-ship lane list` keeps as history: settled, or failed for an item that is finished."""
    if entry.get("delivery_pending") and item_status not in ITEM_FINISHED:  # merged, its delivery owed (sd:9923)
        return False
    return entry.get("status") in LANE_SETTLED or (entry.get("status") in LANE_FAILED and item_status in ITEM_FINISHED)


def lane_section(root: pathlib.Path, environ: dict[str, str]) -> dict[str, Any]:
    """This repository's merge-lane queue: each item's newest entry that is not history (`_lane_history`).

    The lane is the one merge path (WORKFLOW.md), and this report knew
    nothing of it (sd:3495). Read-only, over the connection the database
    sections share, with the queue's own readers, `sd_lane.stored` and
    `sd_lane.enqueue_order`; `sd-ship lane list` is the full view. An entry
    retried later is superseded by the newer one, as `newest_entry` decides.
    The table and the `lane-entry-failed` rows both read this one list, so
    they cannot disagree about a done item's failed entry (sd:5275).
    """
    import sd_lane  # noqa: PLC0415 - only this section reads the lane

    try:
        repository = sd_lane.queue_for(root, environ).repository
    except (sd_lane.LaneError, sd_lib.ConfigError) as error:
        return {"available": False, "reason": str(error), "entries": []}
    connection, reason = _shared_connection("workflow database library")
    if connection is None:
        return {"available": False, "reason": reason, "entries": []}
    try:
        try:
            rows = sd_lane.stored(connection, repository)
            order = sd_lane.enqueue_order(connection, repository)
            item_status = _item_statuses(connection, [row.get("item") for row in rows])
        finally:
            connection.close()
    except Exception as error:
        return {"available": False, "reason": f"lane queue unreadable: {error}", "entries": []}
    newest: dict[Any, dict[str, Any]] = {}
    for row in rows:
        seen = newest.get(row.get("item"))
        if seen is None or order.get(row["id"], 0) > order.get(seen["id"], 0):
            newest[row.get("item")] = row
    entries = [{**{key: row.get(key) for key in LANE_FIELDS}, "item_status": item_status.get(row.get("item"))}
               for row in rows
               if newest.get(row.get("item")) is row and not _lane_history(row, item_status.get(row.get("item")))]
    return {"available": True, "reason": "", "repository": repository, "entries": entries}


def _item_statuses(connection: Any, items: list[Any]) -> dict[Any, str]:
    """Each item's status; an item with no row is absent, so it reads as unknown, never as finished."""
    wanted = sorted({int(item) for item in items if str(item).isdigit()})
    found: dict[Any, str] = {}
    for start in range(0, len(wanted), 500):
        chunk = wanted[start:start + 500]
        found.update(connection.execute(
            f"SELECT id, status FROM item WHERE id IN ({', '.join('?' for _ in chunk)})", chunk))  # nosec B608
    return found


#: The sections `sd today` shows that `sd-status` shows for its repository, in `sd_db.today.ORDER` (sd:5098).
#: `work` is the one table that lists an item in progress with no due date (pack sd:5933).
VIEW_KEYS = ("landing", "delivered", "planned", "blocked", "unscheduled", "work")


def views_section(root: pathlib.Path, environ: dict[str, str]) -> dict[str, Any]:
    """`sd today`'s sections for this repository, read by the same `sd_db.today` functions (sd:5098).

    `repos` is the registered repository the checkout is, as the `repo`
    table spells it, then the companions the `sd.status_companions` setting
    row lists for it; each row names its repository. A failed read is a
    reason, never an empty section; a setting that does not read leaves the
    companions out and says so in `companions_error`.
    """
    connection, reason = _shared_connection("workflow database library", "today")
    if connection is None:
        return {"available": False, "reason": reason, "repos": [], "sections": None}
    try:
        try:
            import sd_db
            from sd_db import today
            from sd_db.repos import companions

            repos, unread = [sd_lib.registered_base(root, sd_db, connection)], ""
            try:
                repos += companions(repos[0], sd_lib.core_setting("status_companions", environ))
            except sd_lib.ConfigError as error:
                unread = f"companions unknown: {error}"
            stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            found = today.sections(connection, repos=repos, now=stamp)
        finally:
            connection.close()
    except Exception as error:  # noqa: BLE001 - a failed read is unknown, named
        return {"available": False, "reason": f"shared database unreadable: {error}", "repos": [], "sections": None}
    return {"available": True, "reason": "", "repos": repos, "companions_error": unread, "now": stamp,
            "sections": found}


def _machine_gate(snapshot: Any) -> dict[str, Any] | None:
    """`today.machine_gate` over the snapshot, or the gate unknown, with why, when that library will not import."""
    sd_lib.import_sd_db()  # the gateway first, as for every sd_db import here
    try:
        from sd_db import today
    except ImportError as error:
        return {"holders": [], "waiters": [], "error": f"gate not read: {error}"}
    return today.machine_gate(snapshot)


def operations_section(environ: dict[str, str]) -> dict[str, Any]:
    """This machine's open report findings and its gate line, the same in every repository (pack sd:5432).

    `sd_db.today.operations` builds both, the function `sd today` prints, over
    the gate snapshot `sd gate status` reads (`machine_snapshot`). A failed
    database read is a reason, never an empty section; the gate reads apart
    from the database, so either can fail alone.
    """
    import sd_gate_slots  # noqa: PLC0415 - only this section reads the gate

    snapshot = sd_gate_slots.machine_snapshot(environ)
    connection, reason = _shared_connection("workflow database library", "today")
    if connection is None:
        return {"available": False, "reason": reason, "host": None, "findings": [], "gate": _machine_gate(snapshot)}
    try:
        try:
            from sd_db import today

            found = today.operations(connection, gate=snapshot)
        finally:
            connection.close()
    except Exception as error:  # noqa: BLE001 - a failed read is unknown, named
        return {"available": False, "reason": f"shared database unreadable: {error}", "host": None,
                "findings": [], "gate": _machine_gate(snapshot)}
    return {"available": True, "reason": "", **found}


def _database_issues(slug: str) -> dict[str, Any]:
    """The shared database, and every absence a reported reason in one shape.

    This used to return `None` for a missing database, which sent the caller
    to the legacy index. sd:719 step 4 retired that index, so the absence is
    reported here the way `jira_section` reports it, naming the library the
    rows live in rather than a verb to run.
    """
    connection, reason = _shared_connection("shared tracker library", "progress")
    if connection is None:
        return {"available": False, "reason": reason, "needs_you": [], "other": []}
    from sd_db.progress import tracker_freshness, tracker_items
    try:
        try:
            rows = tracker_items(connection, tracker="github", repo=slug, state="open")
            freshness = tracker_freshness(connection, "github")
        finally:
            connection.close()
    except Exception as error:
        return {"available": False, "reason": f"shared database unreadable: {error}",
                "needs_you": [], "other": []}
    return {"available": True, "reason": "", "source": "database",
            "freshness": freshness, "needs_you": [], "other": rows}


#: Jira rows the text prints before `… N more` (ruling on sd:5357).
JIRA_ROWS = 10
#: The days `sd.jira_recent_days` reads when unset: the text lists the rows Jira updated inside them.
JIRA_RECENT_DAYS = 30
#: The refusal for a bad `sd.jira_recent_days`; the key's pattern admits a whole number from 1.
JIRA_RECENT_REMEDY = "sd.jira_recent_days must be a whole number of days, 1 or more (unset reads 30)"


def jira_section() -> dict[str, Any]:
    """The operator's Jira involvement, from the shared database, across every repository.

    Not the issues section, and not scoped to the checkout: `issues_section`
    returns `no GitHub remote` before any database is opened, its heading says
    `this repo`, and a Jira row's `repo` is a project key that no committed
    fact ties to a checkout. So this producer takes no root, never asks for
    the slug, and reads `tracker_items` with no `repo` filter. The gate is
    `_database_issues`'s: the library, then `default_path()`, then a
    read-only connection; each absence is a reported reason in the same shape.

    `state=None` because a close must be recorded, not hidden, and every row
    is kept: the assigned-or-filed rule and the `recent_days` window on
    `updated_at` (pack sd:5357) are the renderer's, so `--json` keeps every
    row with its `reason`, `state` and `updated_at`. A bad
    `sd.jira_recent_days` is a reported reason before the database is read.
    """
    try:
        days = int(sd_lib.core_setting("jira_recent_days") or JIRA_RECENT_DAYS)
    except sd_lib.ConfigError as error:
        return {"available": False, "reason": f"{error}: {JIRA_RECENT_REMEDY}", "freshness": None, "rows": []}
    connection, reason = _shared_connection("shared tracker library", "progress")
    if connection is None:
        return {"available": False, "reason": reason, "freshness": None, "rows": []}
    from sd_db.progress import tracker_freshness, tracker_items
    try:
        try:
            rows = tracker_items(connection, tracker="jira", state=None)
            freshness = tracker_freshness(connection, "jira")
        finally:
            connection.close()
    except Exception as error:
        return {"available": False, "reason": f"shared database unreadable: {error}", "freshness": None, "rows": []}
    return {"available": True, "reason": "", "source": "database", "freshness": freshness, "recent_days": days,
            "rows": rows}


def _jira_updated(row: dict[str, Any]) -> datetime.datetime | None:
    """When Jira last updated the row, or None when `updated_at` is absent or does not read."""
    try:
        moment = datetime.datetime.fromisoformat(str(row.get("updated_at") or ""))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=datetime.timezone.utc)


def contributions_section(root: pathlib.Path) -> dict[str, Any]:
    """Read the shared contribution projection without collecting or opening a writer."""
    connection, reason = _shared_connection("shared contribution library", "contributions")
    if connection is None:
        return {"available": False, "reason": reason, "rows": []}
    from sd_db import contributions
    identities = [sd_lib.stored_repo(root)]
    slug = pr_state.remote_slug(root)
    if slug:
        identities.append(slug)
    try:
        try:
            rows = contributions.projection(connection, repo=identities)
        finally:
            connection.close()
    except Exception as error:
        return {"available": False, "reason": f"contributions unreadable: {error}", "rows": []}
    return {"available": True, "reason": "", "source": "database", "rows": rows}


def issues_section(root: pathlib.Path) -> dict[str, Any]:
    """Tracker rows for *this* repository, read from the shared database and never collected.

    Read-only: it opens `sd_db` read-only and only when the file already
    exists, and it never reaches GitHub or Jira. `sd-status` answering in a
    second is worth more than it answering with rows five minutes fresher,
    and the sync has its own command, `sd shadow sync`.

    GitHub rows only, and the reason is a real gap rather than an oversight: a
    GitHub row carries `owner/name`, which is exactly this repository's
    identity, while a Jira row carries a project key that no committed fact ties
    to a checkout. Attributing Jira issues per repository needs a configured
    mapping that does not exist yet; inventing one here would be a config key
    with no decision behind it. The Jira rows have their own section.
    """
    slug = pr_state.remote_slug(root)
    if slug is None:
        return {"available": False, "reason": "no GitHub remote", "needs_you": [], "other": []}
    return _database_issues(slug)


# --------------------------------------------------------------------------
# 9. The actionable inventory -- one producer, several renderings
# --------------------------------------------------------------------------


class Class(NamedTuple):
    """One check that exists, and everything the report needs to know of it.

    `needs` names the collected sections this check reads. A section that
    reports `available: False` was not read, so the check was not asked, and
    `actionable_inventory` marks it `unchecked` rather than letting an empty
    row list read as nothing found. It lives here and not in a producer for
    the reason the table exists at all: a check's data dependency is a fact
    about the check, and a producer that forgot to declare it would go on
    reporting clear over a question nobody asked.
    """

    check: str
    letter: str
    abnormal: bool
    rank: int
    source: str
    what: str
    needs: tuple[str, ...] = ()


#: The enumeration. This tuple is the *only* answer to "which checks exist":
#: the renderer iterates it, the ranking reads `rank` off it, the banner reads
#: `abnormal` off it and `open threads` reads `source` off it. Adding a check
#: means adding a row here and a producer below -- never editing a renderer, a
#: sort, or a list in the skill, which is how those three drift apart.
#:
#: `letter` is a display prefix and nothing else. Identity is `(check, natural
#: key)`, for the reason `action_id` states.
CLASSES = (
    Class("branch-already-merged", "w", True, 10, "work item + git",
          "an open item with delivery evidence"),
    Class("in-progress-without-branch", "w", True, 10, "work item",
          "status: in_progress with no branch: field to work on"),
    Class("branch-unresolvable", "w", True, 10, "work item + git",
          "a non-done item's branch: field naming a ref no local or remote head carries"),
    Class("status-unreadable", "w", True, 10, "work item",
          "an item whose authoritative source will not yield a status"),
    Class("unresolved-concern", "c", True, 20, "## Review ledger",
          "a review concern left open by its own ledger row"),
    Class("lane-entry-failed", "l", True, 25, "merge lane queue",
          "an item whose newest lane entry failed, was skipped or tripped short of a merge", ("lane",)),
    Class("pr-check-failing", "p", True, 30, "open pull requests",
          "an open pull request with a failing check", ("pull_requests",)),
    Class("pr-check-missing", "p", True, 30, "open PRs + protection",
          "an open pull request reporting no check the branch requires",
          ("pull_requests", "protection")),
    Class("dirty-tree-with-open-pr", "p", True, 30, "git + open PRs",
          "uncommitted work on a branch that already has a pull request",
          ("pull_requests",)),
    Class("protection-gap", "g", True, 40, "protection",
          "an enforcement leg missing on the default branch", ("protection",)),
    Class("accepted-gap-standing", "g", False, 45,
          "repo row status declaration accepted_gaps[]",
          "a written acceptance whose until condition nothing re-reads"),
    Class("pr-needs-action", "p", False, 60, "open pull requests",
          "an open pull request waiting on a review or a merge"),
    Class("mirror-sync-pending", "n", False, 75, "~/.claude/pending-mirror-syncs/",
          "a published document whose designated mirror is not written yet"),
    Class("unmerged-branch", "b", False, 80, "origin heads",
          "a branch on origin with no open pull request carrying it"),
    Class("parked-concern", "c", False, 90, "## Review ledger",
          "a concern parked behind a trigger nobody is watching"),
    # R10-D1 is a registry row now, cited here and not in the source cell: an
    # id in a string reads as a copy of the table, and no check can tell the
    # two apart. The skill's table mirrors this cell word for word.
    Class("idle-planning", "w", True, 100, "item activity + idle threshold",
          "an item idle in planning past the 45-day threshold"),
    Class("undated-planning", "w", True, 100, "work item",
          "a planning item with no date to age it by"),
    Class("source-marker", "t", False, 120, "marker scan over the index",
          "a marker left in tracked source"),
    Class("unreadable-concern-row", "c", True, 20,
          "ledger row nothing can classify",
          "a C- row whose disposition this reader does not recognise"),
    Class("undisclosed-tool", "k", False, 125, "skill claims bin/<tool>",
          "a skill disclosing a tool that is not built"),
)

#: Keyed lookup over the same tuple, so no producer restates a rank or a
#: letter. A check name absent here raises at the row that invented it, which
#: is the loud form of "the table is the enumeration".
BY_CHECK = {kind.check: kind for kind in CLASSES}

#: What the counts do **not** contain, printed under `open threads` so the
#: section never implies it swept what it skipped (`design.md:310`). A reader
#: learns the denominator from the output rather than from a design document
#: they do not have open.
EXCLUDED = (
    "archived work items (docs/work/archive/**) for status and branches -- "
    "closed by where they live; their review ledgers are still read",
    "concerns disposed addressed or rebutted -- two of the four dispositions "
    "are closures",
    "Jira rows in the shared database -- no committed fact ties a Jira project "
    "key to a checkout, which is the exclusion `issues_section` already makes",
    "docs/review-learnings.md -- narrative history with no disposition field, "
    "so nothing in it can ever be marked handled",
    "markers outside bin/, dashboard/, tests/ and .github/scripts/ -- in "
    "skills/ and docs/ the word documents the convention instead of instancing it",
)


def action_id(check: str, key: str, width: int = 4) -> str:
    """`<class letter><width hex digits>`: short enough to type, fixed by data.

    Hashed on the **check name**, never on the class letter, and that is the
    whole of C-11. Two checks in one class routinely fire on one object -- a
    pull request that is both `pr-check-failing` and `dirty-tree-with-open-pr`,
    an item that is both `branch-already-merged` and `idle-planning`. Keyed on
    the letter, each pair hashes identically at four digits and at eight, so
    widening cannot separate them and the id a user picks names two different
    actions. The letter is a display prefix; identity is `(check, key)`.

    Nothing here reads a clock, a sequence number or a ledger, so the same data
    yields the same id in every run. That is requirement 7, and it is what
    `implement.md`'s verification 5 diffs two runs to check.
    """
    digest = hashlib.sha1(
        f"{check}\0{key}".encode(), usedforsecurity=False
    ).hexdigest()
    return f"{BY_CHECK[check].letter}{digest[:width]}"


def _row(check: str, key: str, title: str, detail: str, suggest: str,
         age_days: int = 0) -> dict[str, Any]:
    """One inventory row, with everything but the wording read off `CLASSES`."""
    kind = BY_CHECK[check]
    return {
        "id": action_id(check, key),
        "check": check,
        "letter": kind.letter,
        "key": key,
        "title": title,
        "detail": detail,
        "suggest": suggest,
        "rank": kind.rank,
        "abnormal": kind.abnormal,
        "source": kind.source,
        "age_days": age_days,
        "widened": False,
    }


def _widen_collisions(rows: list[dict[str, Any]]) -> None:
    """Rows sharing four hex digits both widen to eight, and record that they did.

    Four digits is 65,536 values, so at ~40 rows this is a genuine accident of
    hashing rather than the structural certainty C-11 found -- handled rather
    than hoped, deterministic within a run, and flagged so the report can print
    a note instead of changing an id in silence.
    """
    seen: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        seen.setdefault(row["id"], []).append(row)
    for clashing in seen.values():
        if len(clashing) < 2:
            continue
        for row in clashing:
            row["id"] = action_id(row["check"], row["key"], width=8)
            row["widened"] = True


def _mark_unasked(sections: dict[str, Any], unchecked: dict[str, str]) -> None:
    """Mark every check whose data a section could not supply.

    Driven off `CLASSES.needs` rather than off a list of GitHub-backed check
    names, so a check added to the table brings its own blindness with it. The
    alternative -- naming the affected checks here -- is the recited inventory
    this file exists to avoid, and it is how eleven of twelve classes came to
    be counted clear on a machine that could not reach GitHub at all.

    `setdefault` because a producer that already knows *why* its own class went
    unread has said something more specific than "the section was unavailable",
    and runs before this does.
    """
    for kind in CLASSES:
        for name in kind.needs:
            section = sections.get(name) or {}
            if section.get("available", True):
                continue
            unchecked.setdefault(
                kind.check,
                str(section.get("reason") or f"{name} could not be read"),
            )
            break


class Inventory(NamedTuple):
    """The rows, and the checks that could not be asked at all.

    Two returns and not one, because they answer different questions and only
    the first is a list of problems. `unchecked` maps a check name to the
    sentence saying why nothing was read for it; requirement 2b is that those
    classes are never folded into the clear count, and a class cannot be kept
    out of a count it was never separated from.
    """

    rows: list[dict[str, Any]]
    unchecked: dict[str, str]


def actionable_inventory(
    root: pathlib.Path,
    sections: dict[str, Any],
    today: datetime.date | None = None,
    environ: dict[str, str] | None = None,
) -> Inventory:
    """Every addressable row this repository carries, ranked.

    One producer, not three (C-3). A work item with a delivery contradiction is
    an abnormality, the top pending row and an unaddressed followup at once;
    three independent producers would give that one fact three ids and three
    wordings. The sections are views over this list -- `abnormal` selects the
    banner, `rank` orders `pending`, `source` groups `open threads` -- so a
    reader who sees one id twice is looking at one object.

    Ranking is `(rank, -age_days, id)`: the class first, the oldest of a class
    next, the id last so the order is total and reproducible. Requirement 4 is
    that a reader can predict it without running it.

    Everything comes from `sections` -- the state `collect` already gathered --
    plus local git and the filesystem, never from a maintained list of known
    problems, which is requirements 2 and 9.

    Every class in `CLASSES` now has a producer, which is the point the table
    stops being a promise. It was the enumeration while five of its rows emitted
    nothing, and that is the whole reason the enumeration lives in the table
    rather than in the renderers.
    """
    day = today or datetime.date.today()
    # Defaulted rather than required: every existing caller passes three
    # arguments, and the one producer that reads the environment reads one
    # variable that is absent on almost every machine.
    env = environ if environ is not None else dict(os.environ)
    work = sections.get("work") or {}
    pulls = sections.get("pull_requests") or {}
    protection = sections.get("protection") or {}
    unchecked: dict[str, str] = {}
    rows: list[dict[str, Any]] = []
    rows += _work_rows(root, work, day)
    lane = sections.get("lane") or {}
    rows += _lane_rows(lane)
    rows += _pull_rows(root, pulls, protection, lane)
    rows += _protection_rows(protection)
    rows += _branch_rows(root, pulls, protection, lane)
    rows += _marker_rows(root)
    rows += _tool_rows(root, unchecked)
    rows += _mirror_rows(root, day, env)
    rows += _concern_rows(root)
    rows += _accepted_rows(protection)
    _mark_unasked(sections, unchecked)
    _widen_collisions(rows)
    rows.sort(key=lambda row: (row["rank"], -row["age_days"], row["id"]))
    return Inventory(rows, unchecked)


#: The three per-class words requirement 2b names. `CLEAR` is assembled into
#: the summary rather than chosen by a formatter, because whether it may be
#: printed at all depends on a different class than the one being described.
CLEAR, FINDINGS, UNCHECKED = "clear", "findings", "unchecked"


def banner(inventory: Inventory) -> dict[str, Any]:
    """The answer to "is anything wrong", before the rest of the report.

    Every abnormal class in `CLASSES` gets a row whether or not it fired, so
    the reader learns what was looked at and not only what was found. A class
    that produced nothing and could be asked is `clear`; one that fired is
    `n finding(s)`; one that could not be asked is `unchecked: <reason>` and
    is counted separately, never as clear.

    The summary is assembled so the word `clear` cannot appear while any class
    is unchecked. That is not a wording preference. A banner that says clear
    over a class it never read asserts health it did not establish, which is
    the failure `protection` already refuses (`Never present the absence of
    gaps you did not read as safety`), and `prd.md:134` checks this exact
    substring with `gh` taken off `PATH`.
    """
    findings = [row for row in inventory.rows if row["abnormal"]]
    classes: list[dict[str, Any]] = []
    for kind in CLASSES:
        if not kind.abnormal:
            continue
        reason = inventory.unchecked.get(kind.check, "")
        count = sum(1 for row in findings if row["check"] == kind.check)
        if reason:
            state, label = UNCHECKED, f"{UNCHECKED}: {reason}"
        elif count:
            state, label = FINDINGS, f"{count} finding{_s(count)}"
        else:
            state, label = CLEAR, CLEAR
        classes.append({
            "check": kind.check,
            "state": state,
            "label": label,
            "count": count,
            "reason": reason,
            "what": kind.what,
        })
    blind = sum(1 for row in classes if row["state"] == UNCHECKED)
    fired = sum(1 for row in classes if row["state"] == FINDINGS)
    head = (
        f"{len(findings)} finding{_s(len(findings))} across "
        f"{fired} check{_s(fired)}"
        if findings else "no findings"
    )
    # Three tails, not two. `all N checks clear` printed beside a non-zero
    # finding count is a sentence that contradicts the clause in front of it,
    # and a reader skimming the second half carries away the wrong answer.
    # When any class is blind the word is not printed at all, which is the
    # rule `prd.md:134` states and `BannerTests` pins.
    if blind:
        tail = f"{blind} of {len(classes)} checks could not run"
    elif fired:
        tail = f"the other {len(classes) - fired} checks {CLEAR}"
    else:
        tail = f"all {len(classes)} checks {CLEAR}"
    return {
        "summary": f"{head}; {tail}",
        "classes": classes,
        "findings": findings,
        "unchecked_classes": blind,
    }


def _s(count: int) -> str:
    """The plural `s`, so the three call sites above stay one line each."""
    return "" if count == 1 else "s"


# -- the work-item producer -------------------------------------------------

#: R10-D1's threshold, read from the library that owns it rather than restated,
#: so "idle in planning" cannot come to mean two different numbers of days.
IDLE_DAYS = sd_lib.DEFAULT_DAYS

#: The library's pattern, not a copy: `tests/test_sd_status.py` pins the parity.
_ITEM_DATE_RE = sd_lib.ITEM_DATE_RE


def _item_date(entry: dict[str, Any]) -> datetime.date | None:
    """The day the item dated itself, or None when nothing dates it.

    `created:` first, because it is what the item says about itself; the
    directory's date prefix second, because every templated item carries one.
    The same order and the same two sources as `sd_lib.item_date`, read off
    the dict this section already holds rather than off a second tree walk.

    This decides `undated-planning` and nothing else. It used to decide
    `idle-planning` too, and that is the defect: it answers when an item began,
    while the check that read it says the item has been neglected since.
    """
    stamps = (str(entry.get("created") or "").strip(), pathlib.PurePosixPath(entry["path"]).name)
    for text in stamps:
        found = _ITEM_DATE_RE.match(str(text))
        if not found:
            continue
        try:
            return datetime.date.fromisoformat(found.group(1))
        except ValueError:
            continue
    return None


def _idle_days(
    entry: dict[str, Any],
    when: datetime.date,
    today: datetime.date,
    marks: dict[str, datetime.date],
) -> int:
    """Days since anything last happened to this item.

    The basis is `sd_lib.last_active` and deliberately not a second copy of
    it, for the reason `IDLE_DAYS` reads `sd_lib.DEFAULT_DAYS` rather than
    restating 45: two definitions of "idle" would let one reader age what the
    other had just stopped calling idle. This wraps that function rather than
    reimplementing it, handing it the same three facts off the dict the work
    section already holds -- the item's own date, the commit that last touched
    its directory, and the database's last stamp for it.

    Never `None`: the caller has already established a date for the item, so
    there is always at least the floor to measure from.
    """
    active_on = sd_lib.last_active(
        when,
        pathlib.PurePosixPath(entry["path"]).name,
        str(entry.get("activity") or ""),
        marks,
    )
    return (today - active_on).days


def _branch_names(root: pathlib.Path) -> set[str] | None:
    """Every branch name this checkout can see, local and remote-tracking.

    Local *and* remote, because a branch pushed but never checked out here is
    live work and calling it absent would put an abnormality on somebody's open
    work -- the sweep item's criterion 5, adopted verbatim. `None` when git
    cannot answer, which its criterion 4 keeps distinct from an empty answer:
    an unresolvable branch is a finding, a git that refused is not.

    Local refs only, as this checkout last heard them: asking the remote would
    put a network call in every run.
    """
    listing = sd_lib.git_output(
        ["for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes"], root
    )
    if listing is None:
        return None
    names = set()
    for ref in listing.split():
        if ref.startswith("refs/heads/"):
            names.add(ref[len("refs/heads/"):])
        elif ref.startswith("refs/remotes/"):
            names.add(ref[len("refs/remotes/"):].split("/", 1)[-1])
    return names


def _closing_items(root: pathlib.Path, refs: tuple[str, ...]) -> set[str]:
    """Read each default ref once; the shared trailer parser decides closure. The commits delivery reads
    (`sd_lib._closed_by`): the first-parent line alone, and a rebase merge's tip by its own ancestor."""
    closed: set[str] = set()
    grep = f"{sd_lib.DELIVERS_TRAILER}|{sd_lib.CLOSES_TRAILER}"
    for ref in dict.fromkeys(refs):
        raw = sd_lib.git_output(["log", "--first-parent", "--format=%H%x1f%P%x1f%B%x1e", "-E", "--grep", grep, ref], root) or ""
        for commit in raw.split("\x1e"):
            if commit.count("\x1f") < 2:
                continue
            sha, parents, message = commit.split("\x1f", 2)
            for line in message.splitlines():
                name, _, value = line.rstrip().partition(" ")
                item = value.strip()
                if (name in (sd_lib.DELIVERS_TRAILER, sd_lib.CLOSES_TRAILER) and item and sd_lib._closes(
                        message, item, parents, functools.partial(sd_lib._ancestor, root, sha.strip()))):
                    closed.add(item)
    return closed


def _work_rows(
    root: pathlib.Path,
    work: dict[str, Any],
    today: datetime.date,
) -> list[dict[str, Any]]:
    """The work-item contradictions, one pass over the items already collected.

    Archived and parked items are skipped for status, branch and age: archived
    is closed by where it lives, and parked is a disposition rather than an
    open thread. Both exclusions are printed, in `EXCLUDED`.

    A slice merge says nothing about completion. Only an explicit closing
    trailer in local default-branch history can contradict an open row.
    No fetch or GitHub lookup is needed to find that positive evidence; the row remains
    authoritative when local history has no closing trailer.
    """
    closing_items: set[str] | None = None
    remote, local_default = sd_lib.upstream(root)
    # The declared base too (sd:13040); an unread policy leaves the default branch, and the row stays authoritative.
    closing_refs: tuple[str, ...] = ()
    for name in sd_lib.landing_branches(root, local_default)[0]:
        closing_refs += (name, f"{remote}/{name}") if remote else (name,)
    heads = _branch_names(root)
    # Once per run, not once per item: `touched` is one `git log` over the item
    # tree, and asking it per item would put a subprocess behind every row.
    marks = sd_lib.touched(root)
    rows: list[dict[str, Any]] = []
    for entry in work.get("items") or []:
        if entry["archived"]:
            continue
        item = pathlib.PurePosixPath(entry["path"]).name
        slug, status, branch = entry["slug"], entry["status"], entry["branch"]
        where = entry["path"]
        if status == "unknown":
            detail = (
                "; ".join(entry.get("inconsistencies") or [])
                or f"{where} yields no status this reader recognises"
            )
            rows.append(_row(
                "status-unreadable", item, slug,
                detail,
                f"resolve the status error for {item}: {detail}; then rerun sd-status",
            ))
        if status == "in_progress" and not branch:
            rows.append(_row(
                "in-progress-without-branch", item, slug,
                f"{where} is in_progress with no branch: field",
                f"the row for {where} has no branch; move the item back with `sd task status <id> planning`",
            ))
        # Not on a done item: its merge deleted the squashed branch, so the
        # field is history, and neither repair below applies (sd:2729).
        if branch and status != "done" and heads is not None and branch not in heads:
            rows.append(_row(
                "branch-unresolvable", item, slug,
                f"{where} names branch {branch}, which no local or remote head has",
                # An in_progress row cannot lose its branch (sd:7659): it takes the live name.
                "fetch the branch, or name the live one with `sd task edit <id> --branch NAME`"
                if status == "in_progress" else
                "fetch the branch, or clear it with `sd task edit <id> --clear-branch`",
            ))
        if status not in ("done", "unknown"):
            if closing_items is None:
                closing_items = _closing_items(root, closing_refs)
            if item in closing_items:
                rows.append(_row(
                    "branch-already-merged", item, slug,
                    f"{where} is {status}, but local default-branch history carries "
                    f"Closes: {item} or Delivers: {item}",
                    f"reconcile the database row for {item} with its closing trailer, "
                    "then rerun sd-status",
                ))
        if status == "planning":
            rows += _age_rows(entry, item, slug, where, today, marks)
    return rows


def _age_rows(
    entry: dict[str, Any],
    item: str,
    slug: str,
    where: str,
    today: datetime.date,
    marks: dict[str, datetime.date],
) -> list[dict[str, Any]]:
    """The two age classes, which are one question asked in two orders.

    `undated-planning` asks whether the item can be aged at all and
    `idle-planning` asks what the age is, so they are mutually exclusive and
    neither is a special case of the other. An item with no date carries no
    age this reader can prove: calling it zero days old would hide it forever
    and infinitely old would sweep whatever nobody dated, which is why the
    absence is its own finding rather than a value.

    Split out of `_work_rows` when the aging basis moved. That function sat at
    the statement ceiling, and this is the half of it that is about one item's
    dates rather than about the tree -- so the ceiling bought the split it
    exists to buy, and was not raised.
    """
    when = _item_date(entry)
    if when is None:
        return [_row(
            "undated-planning", item, slug,
            f"{where} is planning with no created: date and no dated directory",
            f"add a created: date to the item document in {where}, or prefix the folder with YYYY-MM-DD, so idle-planning can age it",
        )]
    age = _idle_days(entry, when, today, marks)
    if age <= IDLE_DAYS:
        return []
    # R10-D1's finding. The id is cited here and kept out of the reason text
    # for the same reason it is out of the `CLASSES` cell above.
    return [_row(
        "idle-planning", item, slug,
        f"{where} has had nothing recorded against it for {age} days, "
        f"past the {IDLE_DAYS}-day idle threshold",
        f"start {slug}, park it, or archive it",
        age,
    )]


# -- the concern-ledger producer --------------------------------------------

#: The candidate anchor, in POSIX ERE because `git grep -E` is what runs it.
#: `\s` and `\b` are GNU/PCRE extensions matching **nothing** here -- the same
#: trap `[[:space:]]` set in the first draft -- so the leading run is ` *` and
#: the right edge is `([^0-9]|$)`. Measured: with `\b`, 0 rows; without it,
#: 624; `git grep -P` agrees at 624 and needs a git built with PCRE, which
#: this cannot assume.
#:
#: The ` *` after the table pipe is load-bearing (C-18): a ledger row written
#: `| C-7 | host | 1 | low | no | parked |` has a space there, and the anchor
#: without it matched none of them.
CONCERN_ANCHOR = r"^ *(\| *|[-*] *)?(\*\*)?C-[0-9]+([^0-9]|$)"

#: The same shape in Python's dialect, which does have `\s`. Used to re-read
#: each hit and recover its id. **Not** used to end absorption -- see
#: `_ROW_START_RE`, which is the half of that job this pattern cannot do.
_CONCERN_RE = re.compile(
    r"^\s*(?:\|\s*)?(?:\*\*)?(?:[-*]\s*(?:\*\*)?)?C-(?P<id>\d+)"
)

#: Where a row *begins*, which is not the same question as where a concern id
#: appears. `_CONCERN_RE` makes every marker optional, so it matches an
#: indented continuation line that merely opens with a cross-reference -- and
#: ledger prose opens with one constantly, because a row's argument is usually
#: about another row. Absorption stopped there and lost the disposition that
#: came after it. Measured on C-120 in the solo-first item: the row says
#: `Addressed` on its fifth line, the third line opens `C-100's rebuild ...`,
#: and the row was reported as disposed in words nothing could read.
#:
#: So an indented line must carry a marker -- a table pipe, a bullet, or both
#: with bold -- to count as a new row. An unindented line still counts without
#: one, because the prose ledgers in the older archived items have no marker
#: at all and a row of theirs starts at column zero.
#:
#: This refines `design.md`'s rule 2, which absorbs "to the next blank line or
#: next candidate row" without saying what makes a line a candidate. It does
#: not reverse it: the rule named the boundary correctly and left the test for
#: it to `_CONCERN_RE`, which was written to *find* ids rather than to bound
#: rows. Named here for the same reason `_concern_shape` names the three-tier
#: rule it split -- the design document records what was designed, and the
#: code says where the code has since gone.
#:
#: Tabs need no separate case: `\s*` reads one exactly as it reads spaces, so
#: a tab-indented line is held to the same marker requirement. A bullet nested
#: *deeper* than the row it follows is still read as a new row rather than as
#: that row's child. Latent, not live, and recorded rather than fixed here.
#:
#: Re-measured on the corpus, and the shape is rarer than the first reading of
#: it: not only does it end none of the 29 rows nothing can classify, it ends
#: none of the 532 rows at all, because across the 26 ledger files a `C-<n>`
#: bullet never once sits deeper than the `C-<n>` bullet above it inside one
#: blank-line-delimited block. Zero occurrences, not zero consequences of
#: occurrences. So the fix would be a rewrite of the one pattern the whole of
#: absorption rests on, validated against a fixture and nothing else, for a
#: shape no ledger in this repository writes. It stays recorded.
#:
#: The live sibling of it is no longer live and no longer here: a row used to
#: swallow the ordinary bullet below it, because this pattern is the only
#: thing that ended absorption and it recognises `C-<n>` rows alone. `_absorb`
#: now ends at any bullet and carries that measurement, since the boundary it
#: describes is the one that moved.
_ROW_START_RE = re.compile(
    r"^\s*(?:\|\s*|[-*]\s*)(?:\*\*)?C-\d+"
    r"|^(?:\*\*)?C-\d+"
)

#: Five vocabularies, enumerated from the corpus rather than from the contract,
#: which has one. `unresolved` appears zero times as a disposition anywhere in
#: this repository; it is carried because the contract names it.
#:
#: **The order is the rule.** `parked` first, because `ACCEPTED and parked` is
#: the common form and such a row is parked. Then the open words, so a row
#: carrying both an open and a closing token reads open: under-reporting an
#: open concern is the worst failure this feature can have. Closing words last
#: -- which is also what makes adding one safe, since it can only ever
#: reclassify a row nothing could read, never an open one.
PARKED_WORDS = ("parked",)
OPEN_WORDS = ("does not pass", "unresolved", "deferred")

#: The middle five are the sixth vocabulary `design.md` named and declined to
#: add, on the grounds that a vocabulary should grow when a row is read and
#: understood rather than when a count is being tuned. The rows were read.
#: `Corrected.`, `Recorded rather than silently recounted.`, `Noted in the
#: registry block`, `superseded here` and `**Confirmed, design changed.**` are
#: dispositions, written by hand in ledgers older than this scanner.
#:
#: Re-measured on the corpus after `_ROW_START_RE` fixed absorption, because
#: the earlier figures here were taken with that defect present and a row read
#: short is a row read wrong: they take unclassifiable rows from 58 of 532 to
#: 33 -- 6.2%, under the 6.5% the design accepted at 16 of 245.
#:
#: They move `open` by zero and `parked` by one, and the one is the point.
#: `STANDING_WORDS` sits *below* this tier, so a row saying both `accepted`
#: and a closing word reads as parked without these five and closed with
#: them. That row is C-182 in the solo-first item: it says `accepted two
#: spellings of one instant`, which is prose about a bug, and `Closed by
#: normalizing at the write`, which is the disposition. Closed is the right
#: answer, so the movement is a rescue and not a reclassification.
#:
#: `restated` is the seventh, and with `supersedes` below it the last one
#: worth having: together they rescue 4 of those 33 and reclassify none,
#: taking the floor to 29 -- 5.5%.
#:
#: `restated` earns 3 of the 4. Two are it in its own right, in the solo-first
#: item:
#: C-163 ends `Restated as the work.` and C-172 ends `Restated as a bare-token
#: shape`, and in both the sentence carrying the word *is* the disposition.
#: The third is honest weakness rather than a rescue earned cleanly. C-7 in
#: `archive/2026-08/2026-08-10-thin-canary-conversion/design.md` is a table
#: with a literal `disposition` column; its disposition cell reads
#: `**verified**`, which this vocabulary does not carry, and `restated`
#: reaches the row from the *evidence* cell -- "explicitly flagged as
#: recomputed rather than restated". Closed is still the right answer, because
#: the prose under that table reads `No unresolved blocker.`, but the word
#: that gets there is in the wrong cell.
#:
#: Rejected, each measured whole-corpus as rescues/reclassifications:
#: `added` 7/0 and `verified` 2/0 are the two that look best by count and are
#: the two worst by reading. `added` appears in 41 row extents, 32 already
#: closed and 2 already open, and two of its seven rescues are plainly wrong
#: -- C-20 in the write-the-test-first item says a no-evidence exit "was added
#: to close a no-evidence hole", which is the finding, not its disposition.
#: `verified` appears in 36, and its second rescue reads C-183's "the commit
#: that claimed `make check exit 0` was verified by the weaker one", which is
#: again prose about the defect. Both are `accepted`'s problem -- ordinary
#: English in a ledger that writes prose -- without `accepted`'s excuse of
#: being a verdict somewhere. `**verified**` in its bold form is exact, 0
#: exposure and C-7's actual disposition cell, and is left out because it
#: rescues nothing `restated` does not already reach: a latent correctness
#: gain, recorded here on the same terms as the one in `_ROW_START_RE`.
#:
#: What the remaining 30 are is not a vocabulary gap. They are review-log
#: entries whose outcome is the last sentence's verb and a different verb each
#: time -- "lands in the commit that removes the lines", "Chosen: tight",
#: "Filtered at the source", "the `design.md` now names it". No word list
#: reads those without reading the prose around them too.
#: `supersedes` is `superseded` missing the tier by one inflection, and C-175
#: in the solo-first item is the row: it opens `supersedes C-173's split`.
#: 1 rescue, 0 reclassifications. Carried as a second literal rather than by
#: stemming, because a stemmer would also fold `noted` into `note`, `notes`
#: and `noting` -- ordinary English three times over -- to win this one row.
#:
#: `removed` is the eighth, and it comes in with `_NAMING_SPAN_RE` rather than
#: on its own: C-162 of the solo-first item disposes itself `Removed from PR
#: 2's reader enumeration`, and until the parked tier stopped reading the
#: `parked` in `the `archived` and `parked` fields` that row never reached
#: this tier at all. Measured whole-corpus: it appears in 16 row extents of
#: 532 -- 13 already closed, 1 parked, 2 that nothing could read -- against
#: `added`'s 41 and `verified`'s 36, which is the exposure figure that
#: rejected both. Both of the two were read. C-2 is in the preserved archive:
#: https://github.com/platypeeps/sd-workflow/blob/8ba8fa7a15fcd4783b42cbe580a04e89149be08d/docs/work/archive/2026-08/2026-08-03-decouple-fleet-refresh-command/design.md#L179
#: Its row is `**C-2** command not shipped to consumers -> consumer-behavior
#: claim removed.`, where the
#: word is the disposition and nothing else in the row is. The other is a
#: prose cross-reference that `_concern_rows` no longer reads as a row, so
#: this tier never sees it. 1 rescue, 0 reclassifications, 0 rows made
#: unreadable.
CLOSED_WORDS = (
    "addressed", "rebutted", "resolved", "fixed", "n/a",
    "corrected", "recorded", "noted", "superseded", "confirmed",
    "restated", "supersedes", "removed",
)

#: `accepted` is checked after everything else because it is the one
#: disposition word that is also ordinary English: "validation accepted a
#: codex provider" is prose, not a verdict. Read last, it can only reach a row
#: no other tier could read, so it inherits the same safety the closing words
#: have. A row that only says `accepted` names a decision that stands, which is
#: what `accepted-gap-standing` calls the same state on the file side.
#:
#: Measured on the corpus: moving it out of `OPEN_WORDS` drops 8 rows whose
#: closing word it was masking and parks the 2 where it is the verdict.
#: `parked` loses none and `open` gains none.
STANDING_WORDS = ("accepted",)


#: A row's own leading bold span, which is the row saying what it is before
#: it says what happened. `**C-18 addressed** -- the C-17 runner-sink rule is
#: **unsound** ...` and `**C-24 -- the bound rule contradicted the
#: closing-state classifier. `addressed`.**` are both this shape.
_HEADER_RE = re.compile(r"^\s*(?:[-*]\s*)?\*\*(.+?)\*\*", re.S)


def _disposition(text: str) -> str:
    """`parked`, `open`, `closed`, or `""` when the row does not say.

    **The header is read first, and only then the whole row.** The tiers
    below answer "which vocabulary does this row touch", which is the wrong
    question for a row that already answered it in its own title: the prose
    after the header is *about the defect*, so it is full of the subject's
    vocabulary -- a rule that `defers`, an `unresolved` path, a `deferred`
    cut -- and under tier order alone any of those outranks an `addressed`
    written four words in.

    Measured on the corpus, and the direction matters because this one only
    ever quietens the banner: reading the header first moves 5 rows, every
    one of them `open` to `closed`, rescues none and loses none. All five
    were read. Four are `**C-N -- <the finding>. `addressed`.**` in the
    write-the-test-first item (C-24, C-25, C-30, C-37) and the fifth is
    `**C-18 addressed**` in `archive/2026-08/2026-08-05-consolidate-git-
    invocation/design.md`. In all five the row says `addressed` in its title
    and then describes the defect, which is where the open token comes from.
    Five of the fourteen rows this feature called open were this misread.

    Rejected, measured the same way: **earliest match wins**, which is the
    same finding aimed at offsets rather than at structure. It fixes those 5
    and 3 more, and then breaks C-182 -- the row `CLOSED_WORDS` is built on,
    which says `accepted two spellings of one instant` before it says `Closed
    by normalizing at the write` -- along with C-42, and moves three parked
    rows. 8 fixed, 5 broken. The header is the narrow form of the same idea
    and the only one that costs nothing: it cannot reach C-182, because a row
    with no bold header still falls through to the tiers unchanged.

    Also rejected: **ignoring matches inside backticks**, on the theory that
    the false opens are collisions with backticked code identifiers. They
    are, but the cure loses far more than it saves -- 0 rescues, 6
    reclassifications and **56 rows made unreadable** -- because this corpus
    writes the verdict itself as inline code. `**C-1 -- acceptance mixed
    committed and worktree state. `addressed`.**` is the house style of an
    entire ledger, and stripping code spans deletes the disposition from it.
    """
    found = _HEADER_RE.match(text)
    if found:
        verdict = _verdict(found.group(1))
        if verdict:
            return verdict
    cell = _verdict_cell(text)
    if cell is not None:
        verdict = _verdict(cell)
        if verdict:
            return verdict
    declared = _declared_verdict(text)
    if declared:
        return declared
    return _verdict(text)


#: Every vocabulary word, longest first so `does not pass` is tried before a
#: shorter word inside it. Built from the five lists rather than restated, so
#: a word added to `CLOSED_WORDS` reaches this tier without a second edit.
_DECLARED_RE = re.compile(
    r"(?<![A-Za-z])("
    + "|".join(
        re.escape(word)
        for word in sorted(
            PARKED_WORDS + OPEN_WORDS + CLOSED_WORDS + STANDING_WORDS,
            key=len,
            reverse=True,
        )
    )
    + r")\s*:",
    re.I,
)

#: Which verdict each word carries, with the tier order preserved: a word in
#: two lists keeps the reading the earliest list gives it, exactly as
#: `_verdict` would resolve it.
_DECLARED_VERDICTS = {
    word: verdict
    for words, verdict in (
        (CLOSED_WORDS, "closed"),
        (STANDING_WORDS, "parked"),
        (OPEN_WORDS, "open"),
        (PARKED_WORDS, "parked"),
    )
    for word in words
}


def _declared_verdict(text: str) -> str:
    """The verdict a row states outright, as `Addressed:` or `Corrected:`.

    The same idea as the bold header and for the same reason: a row that
    announces its disposition in a declarative position has answered the
    question, and the prose after it is *about the defect*, full of the
    subject's own vocabulary. The header tier only reaches a row with a bold
    span; these rows have none, so they fell through to whole-text tier order
    and lost to a word that was never a verdict.

    **Capitalised and followed by a colon**, which is what makes it a
    declaration rather than a mention. `Addressed: the index commit's tree
    holds the raw index` is a verdict; `an unresolved merge` and `open means
    unresolved` are the feature under discussion. The first match wins, so a
    row that declares once and then discusses reads by its declaration.

    Measured on the system corpus, where the shape is written: it moves 3
    rows of 289, rescues 0 unreadable ones and breaks none. Two are `open`
    to `closed` -- C-6 of the one-database item, whose row says `Addressed:`
    and then `open means unresolved`, and C-33 of the runner item, which
    says `Addressed:` and then restores `an unresolved merge`. The third is
    `parked` to `closed`: C-133 of the runner item says `Corrected:`, and
    reports the fixture running to `status=done`, after describing a row
    that `parked at ending`. All three were read before the change was kept.

    It cannot quieten a row that never declares, because a row with no
    `<Word>:` falls through to the tiers unchanged -- the same property that
    makes the header tier safe.
    """
    found = _DECLARED_RE.search(text)
    if not found or not found.group(1)[0].isupper():
        return ""
    return _DECLARED_VERDICTS[found.group(1).lower()]


def _verdict_cell(text: str) -> str | None:
    """A table row's last cell, or `None` when the row is not a table.

    The structural twin of reading the header first, and it exists for the
    same reason. A prose row answers in its title; a table row answers in its
    last column, and every cell before it is *about the defect*, so it carries
    the subject's vocabulary. C-11 in
    `archive/2026-08/2026-08-10-thin-canary-conversion/design.md` is the case:
    its narrative column says a validation "was deferred to a phase-2 refresh"
    and its verdict column says `**addressed**`. Under tier order the
    narrative's `deferred` outranks the verdict's `addressed`, so the row read
    `open` and ranked at 20 in a record nobody can act on.

    The header rule could not reach it. `_HEADER_RE` wants a bold title and a
    table row has none, so the row fell straight through to the tiers.

    Measured on this corpus the same way every other tier change here was
    measured: of **173** table-shaped ledger rows, reading the last cell moves
    exactly **one** -- C-11, `open` to `closed`. It rescues one and loses
    none, and no row moves the other way. That is the whole population, not a
    sample.

    **No minimum cell count, and that is deliberate.** A first draft required
    three cells, reasoning that the verdict is a *column* and a two-cell row
    has none. The guard turned out to be unfalsifiable: with two cells the
    last cell is the row minus its id, so the last-cell read and the tier read
    cannot disagree, and removing the minimum changes no row in the corpus and
    fails no test. A guard whose failing path cannot be exercised is the shape
    this repository keeps removing, so it was removed here rather than kept
    for the comfort of the sentence that justified it.
    """

    row = text.strip()
    if not row.startswith("|"):
        return None
    return [cell.strip() for cell in row.strip("|").split("|")][-1]


#: An inline code span that *names* something rather than closing a clause.
#: `parked` is this corpus's one disposition word that is also one of its own
#: field names, so a row can write it in backticks meaning either. The two
#: uses are told apart by where the span sits in the sentence: a verdict
#: written as code ends its clause -- `` -- `parked`. `` -- while a name
#: written as code is a noun with the rest of its phrase still to come --
#: `` the `archived` and `parked` fields ``. So a span followed by anything
#: other than a full stop or the end of the row is a name, and the lookahead
#: is the whole rule. The optional `**` is for a row whose closing bold
#: marker follows the span's own full stop.
#:
#: **This is deliberately not "ignore matches inside backticks".** That is
#: the wide form `_disposition` rejects, and the same measurement rejects it
#: again from here: applied to every tier this pattern makes 21 rows
#: unreadable, because the house style of two whole ledgers writes the
#: closing verdict itself as a clause-final code span and one blanked span in
#: the middle of a row is enough to lose it.
#:
#: Measured whole-corpus on the parked tier alone. `parked` occurs in 18 of
#: the 532 row extents and 7 of those are inside a code span. Three are the
#: verdict -- C-17 and C-19 of the write-the-test-first item, both `-- `
#: `parked`.`, and C-35 of `archive/2026-09/2026-09-02-dashboard-ack-and-
#: mutation-count/design.md`, which is `deferred with a named reason.
#: `parked`.` -- and this pattern leaves all three parked. The other four are
#: the field name, and all four were reading as parked while their rows said
#: otherwise: C-140, C-152, C-162 and C-168 of the solo-first item, plus the
#: prose cross-reference in the branch-field item that `_concern_rows` no
#: longer reads as a row. C-162 is the row item 484 names, and it is the
#: expensive shape of the misread: a row disposed `Removed from PR 2's
#: reader enumeration` was reported as waiting on a trigger nobody re-reads.
#: 0 rescues, 4 reclassifications, every one `parked` to `closed` and every
#: one read, 0 rows made unreadable, and `open` moves by zero.
#:
#: The failure it can still have is the safe one. A row writing `` `parked`,
#: pending the 3.13 floor `` puts a comma where this rule wants a full stop
#: and reads as unclassifiable rather than as parked -- a louder banner, not
#: a quieter one, which is the direction this section is built to fail in.
_NAMING_SPAN_RE = re.compile(r"`[^`\n]*`(?:\*\*)?(?![.]|\s*$)")


def _verdict(text: str) -> str:
    """The four tiers against one span of text, in order.

    The parked tier reads the text with its naming spans blanked out and the
    other three read it whole, which is `_NAMING_SPAN_RE`'s whole reason for
    existing: `parked` is the one word in these vocabularies that is also a
    field name this repository writes in backticks constantly.
    """
    lowered = text.lower()
    named_blind = _NAMING_SPAN_RE.sub(" ", lowered)
    for words, verdict, span in (
        (PARKED_WORDS, "parked", named_blind), (OPEN_WORDS, "open", lowered),
        (CLOSED_WORDS, "closed", lowered), (STANDING_WORDS, "parked", lowered),
    ):
        for word in words:
            if re.search(rf"(?<![a-z]){re.escape(word)}(?![a-z])", span):
                return verdict
    return ""


def _concern_shape(text: str) -> int:
    """Table beats bold beats bullet beats prose. The ledger of record is the
    most structured row present, and prose *about* a concern is not its
    disposition.

    Without this, a cross-reference decides a concern's fate. Measured on this
    item's own C-4, which is `rebutted` in its table and read as open from a
    `## Log` line that mentions a different concern's parking.

    **Bullet is its own tier, above prose**, which `design.md`'s three-tier
    rule did not separate. A bulleted row is a ledger entry; a sentence that
    happens to open with a `C-` id is not. Folded together, which of the two
    decides the concern is settled by whichever line `git grep` returns first,
    since rows of equal shape keep the one seen first. Re-measured on the
    corpus after `_ROW_START_RE` fixed absorption and again after the
    vocabulary and `_disposition`'s header rule moved nine rows, since the
    earlier figures here were taken with that defect present: the two rules
    still agree exactly -- 474 closed, 9 open, 20 parked, 29 unreadable
    either way, zero
    concerns changing verdict -- so this is a latent defect removed rather
    than a live misclassification corrected. It matters because the largest
    ledger in the corpus, now 182 rows, is written in the non-bold bullet form
    that was sharing a tier with prose.
    """
    stripped = text.lstrip()
    if stripped.startswith("|"):
        return 3
    if "**C-" in text:
        return 2
    return 1 if _BULLET_RE.match(stripped) else 0


#: A bulleted row, for the tier above prose. `[-*]` and then whitespace: the
#: dash alone is not enough, since a prose line may begin with an em dash.
_BULLET_RE = re.compile(r"^[-*]\s")


def _continues_a_sentence(lines: list[str], number: int, text: str) -> bool:
    """Whether a hit is the middle of a sentence rather than a row.

    `CONCERN_ANCHOR` is anchored at the start of a line, so the only prose it
    can match is prose that happens to *wrap* onto a `C-` id: `... the same
    fixed-string quoting that C-4 and` / `C-9 earned.` is one sentence, and
    the second line of it is a hit. Nothing downstream then declines to
    report it, so the section names a concern that has no row -- C-9 has no
    ledger entry anywhere in `2026-09-04-the-plan-interview-is-one-sentence/
    design.md`, and the only place the id appears in that file is inside that
    sentence.

    **The property is the wrap, not the prose shape.** `_ROW_START_RE` warns
    that an unindented row needs no marker, because the prose ledgers in the
    older archived items write a row at column zero with nothing in front of
    it, so "prose shape means not a row" would be wrong as a blanket rule --
    and `test_an_unindented_row_needs_no_marker_to_end_absorption` writes two
    such rows back to back, which the blanket rule would swallow. A row
    *begins a sentence*; a wrap *finishes the one above it*. So a
    prose-shaped hit is discarded only when the line above it neither is
    blank nor ends a sentence, which leaves both a bare prose row that opens
    a block and one that follows another bare prose row still readable.

    The sentence test is `.`, `!` or `?`, and deliberately not `:` or `;`:
    both of those *introduce* what comes next, so a line ending in one is
    still mid-sentence. Measured -- with them counted as terminators two more
    hits survive, `prd.md:513` of the sd-status item and `design.md:460` of
    the plan-interview item, and both are the middle of a list of concern
    ids rather than a row.

    Measured whole-corpus: of the 627 hits, 18 are prose-shaped, **none** of
    the 18 has a blank line above it, and 15 of the 18 continue a sentence.
    The 3 that follow a full stop stay, and none of the three is the row of
    record for its id, so the escape hatch costs nothing today. The 15
    collapse to 6 rows of record, every one of them read: four were reported
    as unreadable -- C-9 above, C-1 in `archive/2026-07/2026-07-28-pin-
    bookkeeping-ci-classifier-trust/implement.md`, and C-3 and C-4 in
    `archive/2026-08/2026-08-11-thin-candidate-loop-shape` -- and two were
    reported as parked from a word inside somebody else's paragraph: C-7 of
    the branch-field item and C-11 of `archive/2026-07/2026-07-30-silence-
    satisfied-scope-advisory/implement.md`. 6 findings that named no row,
    removed; 0 verdicts moved and 0 rows added.
    """
    if _concern_shape(text):
        return False
    previous = lines[number - 2] if number >= 2 else ""
    if not previous.strip():
        return False
    return not _SENTENCE_END_RE.search(previous)


#: A line that finishes its sentence. The trailing class is the markup a
#: sentence can close inside -- a bold span, a quotation, a code span -- so
#: `... (`prd.md:1232-1234`).` and `... is wrong.**` both count.
_SENTENCE_END_RE = re.compile(r"[.!?][\"')*`_\]]*\s*$")


def _absorb(lines: list[str], number: int) -> str:
    """The row plus its continuation, to the next blank line, row or bullet.

    Five lines, and the single largest defect the prototype had: dispositions
    wrap, and reading the matched line alone left 18 rows unclassifiable inside
    the active items where absorbing takes it to 1.

    **A bullet ends the row even when it carries no `C-` id.** Absorption used
    to stop only at `_ROW_START_RE`, so a row followed with no blank line by an
    ordinary bullet swallowed that bullet -- and a verdict is computed over the
    whole absorbed extent, so the next bullet's words could decide the row
    above it. Measured on the corpus: 50 of the 526 rows swallow a foreign
    bullet, and this boundary moves exactly one of them.

    That one is the argument, because the change *adds* a finding and rescues
    none. C-89 of the solo-first item's `prd.md` writes no word from any of the
    five vocabularies in its own ten lines -- it records an operator decision,
    says both issues stay open, and rates itself blocking. It was reported
    `closed` on the strength of `Recorded, not corrected here` in the bullet
    below it, which is about criterion 4 naming a `templates/` directory that
    does not exist. Reading it as unclassifiable is the truer report: an
    unrecognised format has to inflate this count rather than empty it, and a
    row credited with a neighbour's outcome is the quiet failure this section
    is built not to have. The other 49 keep their verdicts and none of them
    now takes it from text it does not own.

    Rejected, measured: **ending at a numbered item too.** C-107 in the same
    file wraps `... was cited at line` onto `21. Line 21 is about rendered
    copies ...`, so its own continuation opens like a list item. Cutting there
    loses the row's own `Addressed.` -- one more finding, again no rescue, and
    this one against a row that was already right.

    Measured and *identical*, so not chosen on evidence: **ending only at a
    bullet at the same or shallower indent** than the row's own. All 50
    over-run rows are bullets at indent 2 and every bullet they swallow sits
    at 2 or at 0, so the two rules absorb the same characters on all 526 rows.
    The narrower one would keep a row's nested child list, which no ledger
    here writes, at the price of disagreeing with `_ROW_START_RE`, which
    already reads a `C-` bullet nested deeper as a new row and not as a child.
    **A blank line then a bullet** is not a boundary at all: absorption ends
    at the blank before it can reach the bullet.

    Item 485 measured 54 over-runs and 3 verdicts decided by foreign text.
    Two of the three are already gone and not by this: C-7 of the branch-field
    item and C-11 of `archive/2026-07/2026-07-30-silence-satisfied-scope-
    advisory/implement.md` were prose-shaped wraps, and `_continues_a_sentence`
    stopped reading either as a row. 50 and 1 are what was left to fix.
    """
    parts: list[str] = []
    for text in lines[number - 1:]:
        if parts and (not text.strip() or _ROW_START_RE.match(text)
                      or _BULLET_RE.match(text.lstrip())):
            break
        parts.append(text.strip())
    return " ".join(parts)


def _concern_rows(root: pathlib.Path) -> list[dict[str, Any]]:
    """Review ledgers, found by row shape and never by heading.

    Headings are not read at all. 75 distinct `##` headings match
    /review|concern/ here and only a handful are ledgers, so a heading-matched
    parser over-matches 81 non-ledgers and still misses the ledgers whose
    heading nobody anticipated.

    Archived items **are** read, the one deliberate exception to the archive
    exclusion, because a parked security acceptance outlives the item it was
    written in. `archive/2026-08/2026-08-26-codex-local-review-adapter` carries
    exactly one, and excluding it because its directory moved would be the
    silent under-report this section exists to prevent.
    """
    listing = sd_lib.git_output(
        ["grep", "-n", "-E", CONCERN_ANCHOR, "--", "docs/work"], root
    )
    best: dict[tuple[str, str], tuple[int, int, str]] = {}
    cache: dict[str, list[str]] = {}
    for hit in (listing or "").split("\n"):
        path, _, rest = hit.partition(":")
        number, _, text = rest.partition(":")
        found = _CONCERN_RE.match(text)
        if not (found and number.isdigit()):
            continue
        if path not in cache:
            cache[path] = _file_lines(root / path)
        if _continues_a_sentence(cache[path], int(number), text):
            continue
        # Keyed on the **full** path. A prototype keying on `split("/")[2]`
        # collapsed 487 archived items into one bucket and lost C-19 outright,
        # which is the one row that most had to survive.
        key = (path, found.group("id"))
        shape = _concern_shape(text)
        if key not in best or shape > best[key][0]:
            best[key] = (shape, int(number), _absorb(cache[path], int(number)))
    rows = []
    for (path, ident), (_, line, text) in sorted(best.items()):
        row = _concern_row(path, ident, line, _disposition(text))
        if row:
            rows.append(row)
    return rows


def _file_lines(path: pathlib.Path) -> list[str]:
    """A file's lines, or none of them when it cannot be read."""
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def _concern_row(
    path: str, ident: str, line: int, verdict: str
) -> dict[str, Any] | None:
    """One ledger row as an inventory row, or `None` when it closed itself."""
    name = f"C-{ident}"
    where = f"{path}:{line}"
    key = f"{path}#{name}"
    if verdict == "closed":
        return None
    if verdict == "parked":
        return _row("parked-concern", key, name,
                    f"{where} parks {name} behind a trigger nothing re-reads",
                    f"re-read {name}'s trigger in {path}, or close the row")
    if verdict == "open":
        return _row("unresolved-concern", key, name,
                    f"{where} leaves {name} open by its own ledger row",
                    f"close {name} in {path}, or record on the row why it stands")
    # Never dropped, and abnormal on purpose: an unrecognised format has to
    # inflate this count rather than empty it, or a sixth vocabulary retires
    # the whole section in silence.
    return _row("unreadable-concern-row", key, name,
                f"{where} disposes {name} in words this reader does not carry",
                f"read {where} and either dispose {name} in the ledger's "
                f"vocabulary or add the word to CLOSED_WORDS")


# -- the accepted-gap producer ----------------------------------------------


def _accepted_rows(protection: dict[str, Any]) -> list[dict[str, Any]]:
    """Written acceptances from the repo row's `status` declaration, standing until read.

    Not abnormal. An acceptance is a decision, and re-flagging a decision as a
    defect is how a banner becomes noise. It is listed because `until` is prose
    nothing re-evaluates: the entry stays true only for as long as somebody
    looks at it, and this is the looking. An entry whose `until` is
    `never` has nothing to re-read, so it lists no row; Protection still
    prints it as accepted (sd:7825).
    """
    rows = []
    for entry in protection.get("accepted") or []:
        ident = str(entry.get("id") or "")
        if not ident:
            continue
        if str(entry.get("until") or "").strip().lower() == "never":
            continue
        rows.append(_row(
            "accepted-gap-standing", ident, ident,
            f"accepted {entry.get('since') or 'at an unrecorded date'}: "
            f"{entry.get('because') or 'no reason recorded'}",
            f"re-read `until {entry.get('until') or 'no condition recorded'}`, "
            f"and drop the entry from {ACKNOWLEDGEMENT_SOURCE} if it "
            f"has come true",
        ))
    return rows


# -- adapters over producers this file and `sd-pr-state` already have --------


def _pull_rows(
    root: pathlib.Path, pulls: dict[str, Any], protection: dict[str, Any],
    lane: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """The four pull-request classes, shaped from `sd-pr-state`'s own rows.

    An adapter and not a producer: `pr_state.describe` already decided what a
    failing check is and what a merge state means, and a second opinion here
    would drift the first time one of them was fixed.

    One limit, recorded rather than papered over: `pr-check-missing` fires when
    the branch requires status checks and the pull request reports **none**.
    Naming *which* required context is absent needs the rollup's check names,
    and `describe` keeps the counts and the failing names only. The class as
    built catches the case that matters -- a pull request whose checks never
    ran against a branch that requires them -- and undercounts the case where
    some ran and one is absent.
    """
    required = (protection.get("detail") or {}).get("required_contexts") or []
    # Under the local gate `sd/local-gate` is posted at prepare and the runner
    # merges, so a queued pull request is waiting on the lane, not on anyone,
    # and no workflow exists to re-run (sd:3495).
    local = sd_lib.ci_mode(root) == "local"
    queued = _lane_branches(lane or {})
    dirty = bool(sd_lib.git_output(
        ["--no-optional-locks", "status", "--porcelain"], root
    ))
    here = sd_lib.git_output(["rev-parse", "--abbrev-ref", "HEAD"], root)
    slug = pulls.get("repo") or "?"
    rows: list[dict[str, Any]] = []
    for pull in pulls.get("pull_requests") or []:
        key = f"{slug}!{pull['number']}"
        title = f"#{pull['number']} {pull['title']}"
        if pull["failing"]:
            rows.append(_row(
                "pr-check-failing", key, title,
                "failing: " + ", ".join(pull["failing"]),
                f"fix what the local gate failed on {pull['url']}, then `sd-ship lane retry <item>`"
                if local else f"fix or re-run the failing checks on {pull['url']}",
            ))
        if required and not pull["checks_total"] and pull["head"] not in queued:
            rows.append(_row(
                "pr-check-missing", key, title,
                f"{pull['base']} requires {len(required)} context(s) and this "
                "pull request reports no check at all",
                f"the gate posts sd/local-gate at prepare; queue {pull['url']} with `sd-ship lane enqueue`"
                if local else f"check that the workflows triggered on {pull['url']}",
            ))
        if dirty and here and pull["head"] == here:
            rows.append(_row(
                "dirty-tree-with-open-pr", key, title,
                f"the tree is dirty on {here}, which already has this pull request",
                "commit or stash the working tree before the pull request moves",
            ))
        if not pull["draft"] and pull["head"] not in queued:
            rows.append(_row(
                "pr-needs-action", key, title,
                f"{pull['mergeable']}/{pull['merge_state']}, review "
                f"{pull['review_decision']}",
                f"review or merge {pull['url']}",
            ))
    return rows


def _lane_branches(lane: dict[str, Any]) -> set[str]:
    """The branches the lane queue holds: its pull request waits on the runner, not on anyone."""
    return {str(entry["branch"]) for entry in lane.get("entries") or [] if entry.get("branch")}


def _lane_ref(lane: dict[str, Any], item: Any) -> str:
    """`system sd:5103` for an item in this lane: the lane's repository is the item's, as `sd-ship` refuses others."""
    sd_lib.import_sd_db()  # the gateway first, as for every sd_db import here
    from sd_db.repos import item_ref  # noqa: PLC0415

    return item_ref(item, lane.get("repository"))


def _lane_rows(lane: dict[str, Any]) -> list[dict[str, Any]]:
    """Each item whose newest lane entry stopped short of a merge (sd:3495)."""
    rows: list[dict[str, Any]] = []
    for entry in lane.get("entries") or []:
        if entry.get("status") == LANE_TRIPPED:  # the circuit breaker's: release or split (pack sd:13602)
            item, breaker = entry.get("item"), entry.get("breaker")
            held = breaker.get("held") if isinstance(breaker, dict) else None
            rows.append(_row(
                "lane-entry-failed", f"sd:{item}", f"{_lane_ref(lane, item)} {entry.get('branch') or ''}".rstrip(),
                f"tripped: {held or 'held by the lane circuit breaker'}",
                f"split the item, or `sd-ship lane release {item}` to run the entry once",
            ))
            continue
        if entry.get("status") not in LANE_FAILED:
            continue
        item = entry.get("item")
        why = entry.get("code") or entry.get("step") or ""
        rows.append(_row(
            "lane-entry-failed", f"sd:{item}", f"{_lane_ref(lane, item)} {entry.get('branch') or ''}".rstrip(),
            str(entry.get("status")) + (f" at {why}" if why else "")
            + (f": {entry['reason']}" if entry.get("reason") else ""),
            f"fix it, then `sd-ship lane retry {item}`; `sd-ship lane list` shows the entry",
        ))
    return rows


def _protection_rows(protection: dict[str, Any]) -> list[dict[str, Any]]:
    """Each open enforcement gap, as `_protection_gaps` already found it.

    Accepted gaps are deliberately not here: `accepted-gap-standing` is its own
    class, at its own rank and not abnormal, because re-flagging a decision as
    a defect is how a banner becomes noise. It is a later step of this item.
    """
    default = protection.get("default_branch") or "the default branch"
    return [
        _row(
            "protection-gap", f"{default}#{gap['id']}", gap["id"], gap["gap"],
            f"close the {gap['id']} gap on {default}, or accept it in "
            f"{ACKNOWLEDGEMENT_SOURCE}",
        )
        for gap in protection.get("gaps") or []
    ]


def _origin_heads(root: pathlib.Path) -> set[str] | None:
    """Every branch origin publishes right now, or None when it cannot be asked.

    **`ls-remote` reads; it does not write**, which is the whole reason this
    class is allowed to ask. `sd-status` never writes -- no cache, no index row,
    no ref -- so `git fetch --prune`, the obvious cure for a remote-tracking ref
    that has outlived its branch, is not a move this tool can make. One call
    per root, never one per item.
    """
    # Through sd_lib's one git policy (timeout, no shell, failure is None): a dead
    # network must not hang a read-only report (sd:3495).
    listing = sd_lib.git_output(["ls-remote", "--heads", "origin"], root)
    if listing is None:
        return None
    return {
        line.split("refs/heads/", 1)[1]
        for line in listing.splitlines() if "refs/heads/" in line
    }


#: What the row says when origin itself could not be asked. The remote-tracking
#: refs are then the only answer there is, and they go stale the moment a pull
#: request is squash-merged with `--delete-branch` by anything but this
#: checkout -- so the row names the prune first, ahead of two actions that are
#: both unrunnable against a branch that is already gone.
#:
#: Deliberately a weaker row rather than an `unchecked` class: `unmerged-branch`
#: is not abnormal, `banner` reports `unchecked` for abnormal classes only, and
#: a reason recorded where nothing prints it is a reason nobody reads.
STALE_REFS = "origin could not be asked; read from this checkout's refs"


def _branch_rows(
    root: pathlib.Path, pulls: dict[str, Any], protection: dict[str, Any],
    lane: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Branches on origin that no open pull request is carrying.

    Every branch on origin, with no filter on the commit subject, because a
    finished branch nobody opened a pull request for is exactly the thread this
    class is for and it does not announce itself in a subject line.

    **The refs say what this checkout last heard, not what origin has.** A
    branch squash-merged and deleted from anywhere else leaves its
    remote-tracking ref standing here until something prunes, and the row built
    off that ref is a ghost: measured on `origin/worktree-agent-a429ba188d801962d`
    after #839 landed, where `git ls-remote --heads origin <name>` printed
    nothing and both of the actions the row named -- open a pull request for
    it, or delete it -- had nothing to act on. So origin is asked, and a
    candidate it does not publish produces no row.

    The refs are still what the row is *built* from: `ls-remote` gives names
    and nothing else, while the detail line wants the last commit's age and
    subject. Origin decides which names survive; the refs describe them.
    """
    default = protection.get("default_branch") or "main"
    # `lane enqueue` pushes the branch before prepare opens its pull request.
    carried = {str(pull["head"]) for pull in pulls.get("pull_requests") or []} | _lane_branches(lane or {})
    published = _origin_heads(root)
    listing = sd_lib.git_output(
        ["for-each-ref",
         "--format=%(refname:short)%09%(committerdate:relative)%09%(contents:subject)",
         "refs/remotes/origin"],
        root,
    )
    rows: list[dict[str, Any]] = []
    for line in (listing or "").split("\n"):
        parts = line.split("\t")
        if len(parts) != 3 or not parts[0].startswith("origin/"):
            continue
        name = parts[0][len("origin/"):]
        if name in ("HEAD", default) or name in carried:
            continue
        if published is not None and name not in published:
            continue
        rows.append(_row(
            "unmerged-branch", parts[0], parts[0],
            f"last commit {parts[1]}: {parts[2]}"
            + ("" if published is not None else f" ({STALE_REFS})"),
            f"open a pull request for {parts[0]}, or delete it"
            if published is not None else
            f"run git fetch --prune, then open a pull request for {parts[0]} "
            "or delete it if it is still there",
        ))
    return rows


# -- the two low-yield producers, counted rather than enumerated -------------

#: Spelled with a group so this file is not its own first hit. The scan is
#: bounded to tracked files under the four code directories: in `skills/` and
#: `docs/` the word documents the convention rather than instancing it, which
#: `EXCLUDED` says out loud.
_MARKER_PATTERN = "TO(DO)|FIX(ME)"
_MARKER_PATHS = ("bin", "dashboard", "tests", ".github/scripts")


def _marker_rows(root: pathlib.Path) -> list[dict[str, Any]]:
    """Markers left in tracked source: one search of the index, not a tree walk.

    The true answer in this repository is zero, and the method is why: a
    recursive grep over the working directory returns four by reaching into
    untracked worktrees, while a scan bounded by the index returns none. The
    zero is worth printing and does not deserve a section, which is what rank
    120 and the counted-not-enumerated rule in `design.md` mean.

    Keyed on the marker text and an ordinal rather than on a line number: a
    line number moves on every edit above it.
    """
    listing = sd_lib.git_output(
        ["grep", "-n", "-E", _MARKER_PATTERN, "--", *_MARKER_PATHS], root
    )
    seen: dict[tuple[str, str], int] = {}
    rows: list[dict[str, Any]] = []
    for line in (listing or "").split("\n"):
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        path, said = parts[0], " ".join(parts[2].split())
        ordinal = seen.get((path, said), 0)
        seen[(path, said)] = ordinal + 1
        rows.append(_row(
            "source-marker", f"{path}#{said}#{ordinal}", said,
            f"{path}:{parts[1]}", f"resolve the marker in {path}, or file it",
        ))
    return rows


#: The two roots that hold a skill. `skills/` is what a path names and the
#: installer renders; `contrib/` is everything `sd skill promote` can still reach.
#: A skill in either is a skill in this pack, which is the same sentence
#: `tests/test_skill_frontmatter.py` writes over its own `ROOTS`, and the two
#: are pinned equal by a test rather than left to agree by coincidence.
SKILL_ROOTS = ("skills", "contrib")

#: The pack's `bin/` starts a path: a `bin/` after a path segment, such as
#: `.venv/bin/python` or `~/.local/bin/sd`, is another directory's.
_DISCLOSED_RE = re.compile(r"(?<![\w./-])bin/(?P<tool>[A-Za-z0-9][A-Za-z0-9_-]*)")

#: The one file suffix `bin/` uses. The regex above stops at the `.`, so a
#: skill writing the true path `lib/sd_pack/sd_handoff_rows.py` discloses the tool
#: `sd_handoff_rows`, and a literal test for that name finds nothing. Named
#: here rather than folded into the regex so the trailing period of an English
#: sentence -- `see bin/sd-tool.` -- cannot be read as an extension.
_MODULE_SUFFIX = ".py"


def skill_surfaces(root: pathlib.Path, unread: list[str] | None = None) -> list[pathlib.Path]:
    """Every `SKILL.md` on disk, under either root in `SKILL_ROOTS`.

    This is the producer's answer to "what is a skill surface", and it exists
    as a named function for the reason `CLASSES` exists: one answer, in one
    place, that a check reads rather than restates. `_tool_rows` used to carry
    its own `(root / "skills").glob("*/SKILL.md")`, which made the enumeration
    an implementation detail of one check -- and the detail was wrong. It never
    opened `contrib/`. Contribution skills were invisible. The class still
    reported health over a directory it had not read. That is the same failure
    the banner refuses when it will not print `clear` over an unchecked class.

    Direction matters. `tests/test_skill_frontmatter.py` already enumerated
    both roots, so the fix is not to teach this file the suite's answer but to
    put the answer where a producer may live: `bin/` cannot import from
    `tests/`, and a check that depended on the suite would invert the
    dependency the pack ships. The suite is free to read this; the pinning is
    `tests/test_sd_status.py`, which asserts the two enumerations return the
    same set and fails the moment either widens or narrows alone.

    Shaped to match the suite exactly: directories under each root that hold
    a `SKILL.md`, sorted by directory name.

    A root that exists but cannot be listed is appended to `unread` as
    `<root>: <error>` and skipped, so the caller can mark its class unchecked
    rather than report health over a tree it did not read. With no `unread`
    list the error propagates: a partial list nobody is told about is worse.
    """
    found: list[pathlib.Path] = []
    for name in SKILL_ROOTS:
        if not (root / name).is_dir():
            continue
        try:
            entries = list((root / name).iterdir())
        except OSError as error:
            if unread is None:
                raise
            unread.append(f"{name}/: {error.strerror or error}")
            continue
        found += [entry / "SKILL.md" for entry in entries
                  if entry.is_dir() and (entry / "SKILL.md").is_file()]
    return sorted(found, key=lambda path: path.parent.name)


def _tool_candidates(tool: str) -> tuple[str, ...]:
    """The filenames under `bin/` that this disclosure could be naming.

    Two, and the second only because `_DISCLOSED_RE` stops at the `.`: a skill
    writing the true path `lib/sd_pack/sd_handoff_rows.py` discloses the tool
    `sd_handoff_rows`, so restoring the suffix asks the question the skill
    actually asked. Resolved by name, never by a directory listing or a
    `bin/sd-*` glob, either of which would also swallow a disclosure no file
    answers. A second suffix in `bin/` is a change to `_MODULE_SUFFIX` alone.

    **Respelling `-` as `_` is deliberately *not* done here**, and an earlier
    revision of this function that did it was wrong. The reasoning was that
    `bin/` holds both executables and the modules they import, so a disclosure
    of `bin/sd-suggest` could be answered by `lib/sd_pack/sd_suggest.py`. It cannot.
    `lib/sd_pack/sd_suggest.py` is an implementation module `bin/sd` imports; the
    command is `sd suggest`, and nothing named `bin/sd-suggest` exists. The
    skill disclosing it said so in the very line the regex matched -- *"There
    is no `bin/sd-suggest` yet"* -- which is word for word what a retired skill
    said about `bin/sd-help`. The transform gave those two identical sentences
    opposite verdicts, and silenced the one whose stem a module happened to
    share.

    Measured over this repository: of the thirteen disclosures in `skills/`,
    the respelling changed exactly one verdict, and that one was a true
    finding. It rescued nothing, because both paths it was meant to rescue --
    `lib/sd_pack/sd_handoff_rows.py` and `lib/sd_pack/sd_setup_github.py` -- are already
    written with underscores by the skills that disclose them, and are
    resolved by the suffix candidate alone.

    The deeper reason it cannot come back: under it, whether a roadmap note is
    reported turns on whether an unrelated module happens to share a stem.
    Someone adding `bin/sd_tool.py` as an implementation detail would silently
    drop the `bin/sd-tool` finding, with nothing in a `sd-status` diff to show
    for it. A check whose correctness rests on unrelated naming is the defect
    this class exists to catch, not a resolution strategy.
    """
    return tuple(dict.fromkeys((tool, tool + _MODULE_SUFFIX)))


def _tool_rows(root: pathlib.Path, unchecked: dict[str, str]) -> list[dict[str, Any]]:
    """Skills disclosing a tool under `bin/` that is not built.

    Exact and low-yield: a known roadmap that would print the same lines every
    run, which is why it sits at rank 125 and is not abnormal.

    Low-yield only while it stays exact. A literal test for `bin/<tool>` called
    two of its six findings against files that are on disk, both of them skills
    quoting a real `.py` path that `_DISCLOSED_RE` had truncated at the `.`,
    and noise in an abnormality report is worse than a missing check because it
    teaches the reader to skim the class. `_tool_candidates` says which
    spellings resolve, and why it stops where it does.

    `design.md`'s natural-key table predates this class and names no key for
    the `k` letter. The key used here is the disclosing file and the tool, and
    it is stable for the same reason the others are: neither endpoint moves
    when an unrelated tool gets built. The key carries the root it was found
    under, so a skill that moves between `skills/` and `contrib/` reads as the
    move it is rather than as a finding that closed and a new one that opened.

    Which files count is `skill_surfaces`, not a glob written here. Reading
    both roots can deliberately add findings. Surfacing them is the point;
    the roadmap they name is a decision for a person, and a check that hid the
    question to keep its own count at zero was answering a different one.
    """
    rows: list[dict[str, Any]] = []
    unread: list[str] = []
    surfaces = skill_surfaces(root, unread)
    if unread:
        unchecked.setdefault("undisclosed-tool", "cannot list " + "; ".join(unread))
    for path in surfaces:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        where = str(path.relative_to(root))
        for tool in sorted({m.group("tool") for m in _DISCLOSED_RE.finditer(text)}):
            if any(
                (root / "bin" / name).is_file()
                for name in _tool_candidates(tool)
            ):
                continue
            rows.append(_row(
                "undisclosed-tool", f"{where}#bin/{tool}", f"bin/{tool}",
                f"{where} names bin/{tool}, which is not built",
                f"build bin/{tool}, or stop disclosing it in {where}",
            ))
    return rows


#: Where the research plugin's `sd_research_publish` leaves a sync request. Read here, never written:
#: this tool derives and stores nothing, and draining is the agent's job.
#: The same environment variable the writer honours, so a test can point both
#: at one directory and a machine that moved the queue moves it once.
MIRROR_QUEUE = "SD_MIRROR_QUEUE"
MIRROR_QUEUE_DEFAULT = "~/.claude/pending-mirror-syncs"


def _mirror_rows(
    root: pathlib.Path, day: datetime.date, environ: dict[str, str],
) -> list[dict[str, Any]]:
    """Queued outward mirrors this repository's renders asked for.

    A render cannot reach Notion or Drive -- it runs in a git hook and in CI,
    neither of which reaches an MCP server -- so it enqueues and an agent
    session drains. One class for every destination, not one each: a queued
    mirror is the same fact and the same remedy wherever it is bound, and the
    request words its own destination so this producer never has to know them.
    Without this class the queue is durable and invisible, which is the worst
    of both: the request keeps saying work is owed and nothing ever says so.
    `skills/_shared/references/publication-contract.md` is the contract.

    Scoped to this repository, because that is what this tool reports on. The
    queue is machine-wide and every request names the repo it came from, so a
    request belonging to another checkout is another checkout's row. A request
    whose repository no longer exists is nobody's row and stays on disk; that
    is a queue nobody drains rather than a status this tool can speak to.

    Not abnormal. A queued mirror is work outstanding, not a defect, and the
    banner is for things that are wrong. Age carries the urgency instead: rows
    of a class sort oldest first, so a request that has sat for a fortnight
    leads the ones written this morning.
    """
    # The directory is not created by looking.
    queue = pathlib.Path(environ.get(MIRROR_QUEUE) or MIRROR_QUEUE_DEFAULT).expanduser()
    found = sorted(queue.glob("*.json")) if queue.is_dir() else []
    if not found:
        return []
    rows: list[dict[str, Any]] = []
    for path in found:
        try:
            request = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            # An unreadable request is not this tool's to diagnose, and a row
            # saying so would fire every run until somebody deleted a file
            # this tool is not allowed to delete.
            continue
        if not isinstance(request, dict):
            continue
        try:
            named = pathlib.Path(str(request.get("repo", ""))).resolve()
        except OSError:
            continue
        if named != root.resolve():
            continue
        document = str(request.get("document") or path.stem)
        # The request words its own destination, so a new destination is a row
        # in the plugin's `DESTINATIONS` and nothing here. The fallback
        # is for a request written before that field existed.
        target = str(request.get("target") or "an unnamed destination")
        try:
            age = (day - datetime.date.fromtimestamp(path.stat().st_mtime)).days
        except (OSError, OverflowError, ValueError):
            age = 0
        rows.append(_row(
            "mirror-sync-pending", path.name, document,
            f"{document} is queued for {target} and not mirrored yet",
            f"drain it with sd-research-repo stage=publish, or delete {path}",
            age_days=max(age, 0),
        ))
    return rows


# --------------------------------------------------------------------------
# Assembly and output
# --------------------------------------------------------------------------


def collect(root: pathlib.Path, environ: dict[str, str], limit: int) -> dict[str, Any]:
    gh = pr_state.probe(root)
    pulls = pr_state.collect(root, limit)
    result = {
        "tool": "sd-status",
        "schema": SCHEMA_VERSION,
        "repo": str(root),
        "pack": pack_banner(),
        "work": work_section(root),
        "pull_requests": pulls,
        "setup": setup_section(root),
        "protection": protection_section(root, gh),
        "handoff": handoff_section(root, environ),
        "backends": backends_section(root),
        "issues": issues_section(root),
        "jira": jira_section(),
        "contributions": contributions_section(root),
        "lane": lane_section(root, environ),
        "views": views_section(root, environ),
        "operations": operations_section(environ),
    }
    inventory = actionable_inventory(root, result, environ=environ)
    result["inventory"] = {"rows": inventory.rows, "unchecked": inventory.unchecked}
    result["abnormalities"] = banner(inventory)
    # `actions` is the uncapped list and `pending` is the first ten of it, so a
    # consumer that wants a row `pending` leaves out has it without
    # re-deriving anything.
    # `next` is an object rather than a string because a caller that acts on
    # the suggestion needs the id it belongs to in the same breath.
    result["actions"] = inventory.rows
    result["next"] = next_action(inventory.rows)
    return result


def next_action(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The one row the report points at, or `None` when there is nothing."""
    if not rows:
        return None
    top = rows[0]
    return {"id": top["id"], "check": top["check"], "suggest": top["suggest"]}


def render_actions(rows: list[dict[str, Any]], stream: TextIO) -> None:
    """Every row, uncapped, one per line, id first.

    `pending` caps at ten because a report is read whole; this is the list a
    caller pipes, so capping it would make the cap the interface. The count
    leads so a reader knows the length before the lines scroll past.
    """
    write = stream.write
    write(f"{len(rows)} actionable\n")
    _widened_note(rows, write)
    for row in rows:
        write(f"{row['id']} {row['check']:<{CHECK_WIDTH}} {row['title']}\n")
        write(f"  {row['suggest']}\n")


def _render_pack(result: dict[str, Any], write: Any) -> None:
    pack = result["pack"]
    dirty = ", dirty" if pack["dirty"] else ""
    # A detached checkout is pinned on purpose (system sd:3097), not a fault (sd:5675).
    branch = "pinned" if pack["branch"] == "HEAD" else pack["branch"]
    write(f"sd-status: {result['repo']}\n")
    write(f"  pack: {pack['root']} ({branch} @ {pack['head']}{dirty})\n")


#: A backlog of a hundred `planning` items is a real state of the world (it is
#: what the step-7 sweep exists to drain) but printing all hundred buries every
#: section under it. Items being worked are always listed; the rest are listed
#: to this many and then counted. The counts line above never elides anything.
LISTED_ITEMS = 20
_ACTIVE_FIRST = ("in_progress", "ready", "unknown")


def _always_listed(entry: dict[str, Any]) -> bool:
    return entry["status"] in _ACTIVE_FIRST or bool(entry["inconsistencies"])


def _render_work(work: dict[str, Any], write: Any) -> None:
    live = [entry for entry in work["items"] if not entry["archived"]]
    # An item with a finding is always listed, whatever its status. A stale
    # `status:` line and a `done` row nothing marked are both reported on
    # items the elision below would otherwise drop past the twentieth, and a
    # finding printed nowhere a human looks is the failure this section exists
    # to avoid -- the same reasoning the protection section states at length.
    shown = [entry for entry in live if _always_listed(entry)]
    rest = [entry for entry in live if not _always_listed(entry)]
    listed = shown + rest[:LISTED_ITEMS]
    _heading(write, "Work items", len(live))
    if listed:
        _table(write, ["State", "Item"], [[entry["status"], entry["slug"]] for entry in listed], flex="Item")
    for entry in listed:
        for problem in entry["inconsistencies"]:
            write(f"  ! {entry['slug']}: {problem}\n")
    if len(rest) > LISTED_ITEMS:
        write(f"  ... and {len(rest) - LISTED_ITEMS} more not being worked\n")
    if work["total"]:
        counts = ", ".join(f"{name} {count}" for name, count in sorted(work["counts"].items()))
        write(f"  {work['total']} items ({work['active']} active): {counts}\n")


def _render_protection(section: dict[str, Any], write: Any) -> None:
    """Gaps, acceptances and merge-setting flags, one table row each: `ID`, `State`, `Detail`.

    Unavailable protection counts `unknown`, never 0: a gap list nobody could
    read is not an empty one. A malformed acknowledgement is a fact about the
    repo row, not about GitHub, so its gap still prints there -- without it
    the declaration would reach `--json` and never the terminal, a file that
    silently accepts nothing, which is the failure this feature exists to avoid.
    """
    accepted = section.get("accepted") or []
    rows = [[gap["id"], "gap", gap["gap"]] for gap in section["gaps"]]
    if section["available"]:
        rows += [[entry["id"], "accepted", f"{entry['since']}: {entry['because']}"] for entry in accepted]
        rows += [[flag["id"], "flag" if flag["flagged"] else "ok", flag["gap"] if flag["flagged"] else flag["value"]]
                 for flag in section["merge_settings"]]
    _heading(write, "Protection", len(rows) if section["available"] else None)
    if rows:
        _table(write, ["ID", "State", "Detail"], rows, flex="Detail", whole=("Detail",))
    if not section["available"]:
        write(f"  unavailable: {section['reason']}\n")
    else:
        branch = section["default_branch"]
        # The all-clear is claimed only when there is genuinely nothing to
        # report. An accepted finding is not an absent one, and printing
        # "fully enforcing" over the top of one would be the tool lying about
        # a state the repository deliberately wrote down.
        if section.get("protected") is None:
            # The classic endpoint answered a token that may not look. Not
            # the all-clear and not the `unprotected` finding: unknown, said.
            write(f"  {branch}: protection unknown -- {section['reason']}\n")
        elif not section["gaps"] and not accepted:
            write(f"  {branch}: protection is fully enforcing -- admins included, "
                  "checks strict and matched, review required\n")
        for gap in section["gaps"]:
            if gap.get("acknowledgement_stale"):
                write(f"  ! {gap['id']}: {gap['acknowledgement_stale']}\n")
        for entry in accepted:
            # The end condition prints every run beside the acceptance: it is
            # what stops this being a permanent silence nobody rereads.
            write(f"  {entry['id']} until: {entry['until']}\n")
    for note in section["detail"].get("workflow_notes") or []:
        write(f"  note: {note}\n")


def _render_handoff(section: dict[str, Any], write: Any) -> None:
    """The pending packet as one table row; a packet that did not read counts `unknown`, never 0."""
    packet = section["packet"]
    if packet["pending"]:
        _heading(write, "Resumable handoffs", 1)
        _table(write, ["State", "Age", "Item", "Directory", "Summary"],
               [["pending", str(packet.get("age")), str(packet.get("item")), packet["directory"],
                 str(packet.get("summary"))]], flex="Summary", whole=("Directory", "Summary"))
        write(f"  {packet['detail']}\n")
        return
    readable = "consumed" in packet or packet["detail"] == NO_PACKET
    _heading(write, "Resumable handoffs", 0 if readable else None)
    write(f"  packet: {packet['detail'] or 'unreadable: not a JSON object'}\n")


#: `pending` is capped so a hundred-row backlog does not bury the nine
#: sections under it. The cap is stated with its denominator on the same line,
#: because a list that silently elides is worse than no list: `open threads`
#: is where the full count lives.
PENDING_LIMIT = 10

#: The banner is the judgement, not the list. A class with 35 findings would
#: otherwise push the other eleven sections off the screen, which is the
#: failure `design.md` names under rejected alternatives -- the banner
#: becoming the section people skim. The class line always carries the true
#: count, so eliding under it is honest as long as the elision says so, and
#: `pending` ranks what is elided.
BANNER_LIMIT = 3

#: Column widths are measured off `CLASSES`, never typed. A check added to
#: that tuple widens the column on the next run; a hardcoded number would let
#: one long name break the alignment of every other line silently.
CHECK_WIDTH = max(len(kind.check) for kind in CLASSES)


def _render_banner(section: dict[str, Any], write: Any) -> None:
    """Every abnormal class, whether or not it fired, as a row: check, state, findings.

    A class that produced nothing is `clear`, one that fired carries its
    count, and one that could not be asked is `unchecked` with `-` for its
    count and its reason on a line under the table. The third is why this
    section lists classes rather than only findings: a reader who sees every
    class learns what was looked at, and a missing row would read as health
    nobody established. The findings follow in a second table, at most
    `BANNER_LIMIT` per class, each elision counted on its own line.
    """
    classes = section["classes"]
    _heading(write, "Abnormalities", len(classes))
    if classes:
        _table(write, ["Check", "State", "Findings"],
               [[row["check"], row["state"], "-" if row["state"] == UNCHECKED else str(row["count"])]
                for row in classes])
    for row in classes:
        if row["state"] == UNCHECKED:
            write(f"  {row['check']}: {row['label']}\n")
    write(f"  {section['summary']}\n")
    shown: list[list[str]] = []
    held: list[str] = []
    for row in classes:
        fired = [found for found in section["findings"] if found["check"] == row["check"]]
        shown += [[found["id"], found["check"], found["detail"]] for found in fired[:BANNER_LIMIT]]
        if len(fired) > BANNER_LIMIT:
            held.append(f"  {row['check']}: ... {len(fired) - BANNER_LIMIT} more, ranked in `pending`\n")
    if shown:
        _table(write, ["ID", "Check", "Detail"], shown, flex="Detail", whole=("Detail",))
    for line in held:
        write(line)


def _widened_note(rows: list[dict[str, Any]], write: Any) -> None:
    """Name the ids that widened, or print nothing.

    `_widen_collisions` has set `widened` since step 2 and no renderer read it,
    so the mitigation `design.md:540` accepts the collision risk on -- "the
    note printed on collision is what makes the change visible rather than
    silent" -- did not exist: the id simply changed between runs and only
    `--json` said why. The ids are named rather than counted because the reader
    who needs this is the one holding the four-digit id that stopped working.
    """
    widened = sorted({row["id"] for row in rows if row.get("widened")})
    if not widened:
        return
    write(f"  {len(widened)} ids widened to eight digits to stay distinct: "
          f"{', '.join(widened)}\n")


def _heading(write: Any, name: str, count: int | None) -> None:
    """`<Section> (<count>)`, as `sd today` heads a section (sd:5357); `None` is a count nobody could read."""
    write(f"\n{name} ({'unknown' if count is None else count})\n")


def _table(write: Any, heads: list[str], rows: list[list[str]], *, flex: str = "Title",
           whole: tuple[str, ...] = (), width: int | None = None) -> None:
    """Rows as `sd today`'s tables print them (sd:5098), indented under the section heading.

    A `whole` column's cell that the table cuts prints whole under it, as
    `<first cell> <column>: <text>`, the way `sd-pr-state` prints a cut cell:
    a finding, a reason or a path is not a title, and a cut one says less
    than the record holds.
    """
    import sd_views  # noqa: PLC0415 - only the table sections need it

    width = width or shutil.get_terminal_size((sd_views.DEFAULT_WIDTH, 24)).columns - 2
    for line in sd_views.table(heads, rows, width, flex):
        write(f"  {line}\n")
    sizes = sd_views.widths(heads, rows, width, flex)
    for row in rows:
        for name in whole:
            text = " ".join(row[heads.index(name)].split())
            if len(text) > sizes[heads.index(name)]:
                write(f"  {row[0]} {name.lower()}: {text}\n")


def _render_pending(rows: list[dict[str, Any]], write: Any) -> None:
    """The whole inventory by rank, capped, with the cap's denominator under the table."""
    _heading(write, "Pending", len(rows))
    if not rows:
        return
    shown = rows[:PENDING_LIMIT]
    _table(write, ["ID", "Check", "Title"], [[row["id"], row["check"], row["title"]] for row in shown])
    write(f"  {len(shown)} of {len(rows)}, by rank\n")
    _widened_note(rows, write)


def _render_next(rows: list[dict[str, Any]], write: Any) -> None:
    """One row's `suggest`, from the top of `pending`, as a one-row table.

    Deliberately the same row rather than a fourth judgement: the id printed
    here appears in `pending` and, when abnormal, in `abnormalities`, and a
    reader who sees it three times is looking at one object. The suggestion
    is the instruction, so a cut one prints whole under the table.
    """
    _heading(write, "Next", 1 if rows else 0)
    if not rows:
        return
    top = rows[0]
    _table(write, ["ID", "Check", "Suggest"], [[top["id"], top["check"], top["suggest"]]],
           flex="Suggest", whole=("Suggest",))


def _render_views(section: dict[str, Any] | None, write: Any, *, now: datetime.datetime | None = None,
                  width: int | None = None) -> None:
    """`sd today`'s sections for this repository, in the layout `sd today` prints them (sd:5098).

    The heading counts the repositories, one table row each, this one first.
    The block is indented two spaces like every other section's body, so its
    one heading stays the only column-0 line and the skeleton stays fixed.
    """
    import sd_views  # noqa: PLC0415 - only this section renders tables

    heading = "Work across the shared database"
    if not section or not section["available"]:
        _heading(write, heading, None)
        write(f"  ! {section['reason'] if section else 'not collected'}\n")
        return
    columns = (width or shutil.get_terminal_size((sd_views.DEFAULT_WIDTH, 24)).columns) - 2
    _heading(write, heading, len(section["repos"]))
    _table(write, ["Repo", "Role"], [[sd_views.repo_short(repo), "companion" if index else "this repo"]
                                     for index, repo in enumerate(section["repos"])], width=columns)
    if section.get("companions_error"):
        write(f"  ! {section['companions_error']}\n")
    moment = now or datetime.datetime.fromisoformat(section["now"].replace("Z", "+00:00"))
    text = sd_views.render_sections(section["sections"], now=moment, width=columns, keys=VIEW_KEYS)
    write("".join(f"  {line}" if line.strip() else line for line in text.splitlines(keepends=True)))


def _render_operations(section: dict[str, Any] | None, write: Any, *, now: datetime.datetime | None = None,
                       width: int | None = None) -> None:
    """`sd today`'s Operations rows for this machine, uncapped, a cut finding whole under the table (pack sd:5432)."""
    import sd_views  # noqa: PLC0415 - only the table sections need it

    heading = sd_views.HEADINGS["operations"]
    if not section or not section["available"]:
        _heading(write, heading, None)
        write(f"  ! {section['reason'] if section else 'not collected'}\n")
    else:
        rows = section["findings"]
        _heading(write, heading, len(rows))
        if rows:
            _table(write, ["ID", "Job", "Finding"], [[f"#{row['id']}", row["job"], row["finding"]] for row in rows],
                   flex="Finding", whole=("Finding",), width=width)
    gate = section.get("gate") if section else {"error": "not collected"}
    for line in sd_views.gate_line(gate, now or datetime.datetime.now(datetime.timezone.utc)):
        write(f"  {line}\n")


def _render_threads(rows: list[dict[str, Any]], write: Any) -> None:
    """Per-source counts over the same list, and what was not swept.

    The counts give `pending`'s cap a denominator per source. The exclusions
    are printed rather than implied, so the section never reads as a claim to
    have swept what it declined to read. The heading counts sources.
    """
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["source"]] = counts.get(row["source"], 0) + 1
    ordered = [[kind.source, str(counts.pop(kind.source))] for kind in CLASSES if kind.source in counts]
    _heading(write, "Open threads", len(ordered))
    if ordered:
        _table(write, ["Source", "Rows"], ordered, flex="Source")
    write("  not swept, and named so the counts above are not read as total:\n")
    for reason in EXCLUDED:
        write(f"    - {reason}\n")


def render(result: dict[str, Any], stream: TextIO) -> None:
    write = stream.write
    _render_pack(result, write)
    rows = result["inventory"]["rows"]
    _render_banner(result["abnormalities"], write)
    _render_pending(rows, write)
    _render_next(rows, write)
    _render_views(result.get("views"), write)
    _render_operations(result.get("operations"), write)
    _render_threads(rows, write)
    _render_work(result["work"], write)
    _render_contributions(result.get("contributions"), write)

    pulls = result["pull_requests"]
    _heading(write, "Open pull requests", len(pulls["pull_requests"]) if pulls["available"] else None)
    if not pulls["available"] or pulls["pull_requests"]:
        pr_state.render_pulls(pulls, stream)
    _render_lane(result.get("lane"), write)
    _render_setup(result["setup"], write)
    _render_issues(result["issues"], write)
    _render_jira(result["jira"], write)
    _render_protection(result["protection"], write)
    _render_handoff(result["handoff"], write)

    backends = result["backends"]
    _heading(write, "Backends", len(backends))
    if backends:
        _table(write, ["Backend", "State"], [[entry["backend"], entry["state"]] for entry in backends],
               whole=("State",))


def _render_setup(setup: dict[str, Any], write: Any) -> None:
    """Key and value, as a Field and Value table; every value prints whole."""
    rows = [["mode", setup["mode"]]]
    if setup["mode_error"]:
        rows.append(["mode error", setup["mode_error"]])
    if setup.get("demoted"):
        rows.append(["lowered to guest", setup["demoted"]])
    # Named, not counted: the operator moves these by path. Ten is where a
    # list stops being a list and becomes a screenful, and the tail is one
    # line saying how much was not shown.
    shared = setup.get("shared_tree") or []
    rows += [["shared tree", path] for path in shared[:10]]
    rows.append(["entrypoints", f"{setup['source'] or 'none'} ({setup['detected']})"])
    rows += [[name, " ".join(argv)] for name, argv in setup["entrypoints"].items()]
    _heading(write, "Detected setup", len(rows))
    _table(write, ["Field", "Value"], rows, flex="Value", whole=("Value",))
    if shared:
        write(f"  already in the shared tree ({len(shared)}), yours to move"
              + (f"; ... and {len(shared) - 10} more" if len(shared) > 10 else "") + "\n")


def _render_lane(section: dict[str, Any] | None, write: Any) -> None:
    heading = "Merge lane, this repo, shared database"
    if not section or not section["available"]:
        _heading(write, heading, None)
        write(f"  ! {section['reason'] if section else 'not collected'}\n")
        return
    _heading(write, heading, len(section["entries"]))
    if not section["entries"]:
        return
    import sd_views  # noqa: PLC0415 - only the table sections need it

    repo = sd_views.repo_short(section.get("repository"))
    _table(write, ["ID", "Repo", "State", "At", "Held", "Branch"],
           [[f"#{entry['item']}", repo, entry["status"], entry.get("code") or entry.get("step") or "-",
             "held" if entry.get("held") else "-", entry.get("branch") or "-"] for entry in section["entries"]])
    for entry in section["entries"]:
        if entry.get("reason") and entry["status"] in LANE_FAILED:
            write(f"  {_lane_ref(section, entry['item'])}: {entry['reason']}\n")


#: A GitHub pull request or issue URL, read for its short `<name>#<number>` cell.
_GITHUB_REF = re.compile(r"github\.com/[^/]+/([^/]+)/(?:pull|issues)/([0-9]+)")


def _contribution_ref(row: dict[str, Any]) -> str:
    """`widget#7` for a pull request or issue, else the key (`item:14`): a URL key is wider than a cell."""
    found = _GITHUB_REF.search(str(row.get("url") or row.get("issue_url") or row.get("key") or ""))
    return f"{found[1]}#{found[2]}" if found else str(row.get("key") or "-")


def _render_contributions(section: dict[str, Any] | None, write: Any) -> None:
    """One table row per contribution, capped per lane, in the library's order; every field is `--json`'s and `show`'s.

    JSON string encoding of the title and the reasons keeps external text from
    injecting terminal controls or a second status heading.
    """
    heading = "Contributions, this repo, shared database order"
    if not section or not section["available"]:
        _heading(write, heading, None)
        write("  ! " + json.dumps(section["reason"] if section else "not collected", ensure_ascii=False) + "\n")
        return
    import sd_views  # noqa: PLC0415 - only the table sections need it

    rows = section["rows"]
    _heading(write, heading, len(rows))
    # The first `sd_views.ROWS` of each lane, in the library's order; the rest
    # are counted per lane and live on the dashboard's Contributions page.
    seen: dict[str, int] = {}
    shown = []
    for row in rows:
        lane = str(row.get("lane") or "-")
        seen[lane] = seen.get(lane, 0) + 1
        if seen[lane] <= sd_views.ROWS:
            shown.append(row)
    now = datetime.datetime.now(datetime.timezone.utc)
    if rows:
        _table(write, ["State", "Ref", "Item", "Settled", "Title"],
               [[str(row.get("lane") or "-"), _contribution_ref(row),
                 f"sd:{row['item_id']}" if row.get("item_id") else "-",
                 sd_views.local(row.get("merged_at") or row.get("closed_at"), now),
                 json.dumps(row.get("title"), ensure_ascii=False)] for row in shown])
    for lane, count in seen.items():
        if count > sd_views.ROWS:
            write(f"  … {count - sd_views.ROWS} more {lane}\n")
    if len(shown) < len(rows):
        write("  every row: the dashboard's Contributions page, or `sd task contribution list`\n")
    for row in shown:
        if row.get("reasons"):
            write(f"  {_contribution_ref(row)} reasons: {json.dumps(row['reasons'], ensure_ascii=False)}\n")
    write("  external activity and dependency readiness do not complete local tasks\n")
    if rows:
        write("  every field: `sd task contribution show <key> --json`, or `sd-status --json`\n")


def _render_issues(issues: dict[str, Any], write: Any) -> None:
    """Every open issue, the needs-you rows first; the title is external text, so quoted like Jira's."""
    heading = "Issues, this repo, shared database"
    if not issues["available"]:
        _heading(write, heading, None)
        write(f"  ! {issues['reason']}\n")
        return
    needs, other = issues["needs_you"], issues["other"]
    _heading(write, heading, len(needs) + len(other))
    if needs or other:
        _table(write, ["Number", "Why", "Title"],
               [[f"#{row.get('number')}", ", ".join(row.get("why") or []) or "-",
                 json.dumps(row.get("title"), ensure_ascii=False)] for row in [*needs, *other]])
        write(f"  needs you: {len(needs)}; other open: {len(other)}\n")
    freshness = issues.get("freshness")
    if freshness:
        write(f"  external context: {freshness['state']}; last successful sync "
              f"{freshness.get('last_success_at') or 'never'}\n")
        write("  local work progress is independent; refresh with `sd shadow sync`\n")


def _render_jira(section: dict[str, Any], write: Any) -> None:
    heading = "Jira, shared database, all repositories"
    if not section["available"]:
        _heading(write, heading, None)
        write(f"  ! {section['reason']}\n")
        return
    sd_lib.import_sd_db()  # the gateway first, as for every sd_db import here
    from sd_db.repos import MINE

    # Only the operator's own rows (ruling on sd:5357), open or closed, that
    # Jira updated in the last `recent_days`: a watched or unknown row stays
    # in `--json`, not in the worklist. `last_seen` cannot date a row, since
    # it moves on every sync; a row with no `updated_at` is hidden and
    # counted, never listed as recent. Every stored row of those, whatever the
    # freshness line says: a truncated first run stored what it saw and the
    # verb reported writing it.
    days = section.get("recent_days") or JIRA_RECENT_DAYS
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)
    mine = [row for row in section["rows"] if row.get("reason") in MINE]
    rows = [row for row in mine if (moment := _jira_updated(row)) is not None and moment >= cutoff]
    rows.sort(key=lambda row: (row.get("state") or "").lower() != "open")
    _heading(write, heading, len(rows))
    # The key is the URL tail and nothing formats `number`, which a Jira row
    # does not have. The title is external text, quoted for the same reason
    # `_render_contributions` quotes its rows: a newline or an escape in a
    # Jira summary would otherwise print as a second heading.
    if rows:
        _table(write, ["Key", "State", "Reason", "Title"],
               [[str(row.get("url") or "").rpartition("/")[2], (row.get("state") or "").lower(),
                 str(row["reason"]), json.dumps(row.get("title"), ensure_ascii=False)]
                for row in rows[:JIRA_ROWS]])
    if len(rows) > JIRA_ROWS:
        write(f"  … {len(rows) - JIRA_ROWS} more\n")
    if hidden := len(mine) - len(rows):
        write(f"  {hidden} hidden: not updated in the last {days} days, or never dated; "
              f"`sd.jira_recent_days` sets {days}\n")
    # Keyed on `last_success_at`, not on the state word: `tracker_freshness`
    # says `degraded`, not `never`, once one failed heartbeat exists, and an
    # unconfigured Jira writes one every night.
    freshness = section.get("freshness") or {}
    if not freshness.get("last_success_at"):
        reason = freshness.get("reason") or ""
        write("  never collected" + (f" ({reason})" if reason else "") + "\n")
    else:
        write(f"  external context: {freshness['state']}; last successful sync "
              f"{freshness['last_success_at']}\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sd-status",
        description=(
            "Read-only status for the repository enclosing the current "
            "directory. Derives everything; stores nothing."
        ),
    )
    parser.add_argument("--json", action="store_true", help="emit one machine-readable object")
    parser.add_argument(
        "--actions",
        action="store_true",
        help="list every actionable row by id, uncapped, one per line",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=pr_state.DEFAULT_LIMIT,
        metavar="N",
        help=f"most pull requests to list (default: {pr_state.DEFAULT_LIMIT})",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = sd_lib.parse_in_directory(build_parser(), argv)
    try:
        if args.limit <= 0:
            raise UsageError("--limit takes a positive number of pull requests")
        root = sd_lib.repo_root()
        if root is None:
            raise UsageError(f"{pathlib.Path.cwd()} is not inside a git repository")
        with sd_lib.git_read_memo():
            result = collect(root, dict(os.environ), args.limit)
    except sd_lib.ConfigError as error:
        print(f"sd-status: error: {error}", file=sys.stderr)
        return 2
    except UsageError as error:
        print(f"sd-status: error: {error}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    elif args.actions:
        render_actions(result["actions"], sys.stdout)
    else:
        render(result, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
