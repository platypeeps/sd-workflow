"""The pack's service surface for workflow, plugins, stores and config.

`sd today`, `sd task`, `sd work`, and `sd writing` use the same database
operations as the dashboard. Ordinary task progress needs no repository or
GitHub issue. Code delivery records verified commit evidence separately.

`sd store items` reads workflow rows. `sd store list` reads a plugin's artifact
rows from the database (the `db` store driver); the vault holds only one HTML
page per base. Where a plugin artifact kind is kept comes
from the manifest's `store` block -- a sibling of `dashboard`, not a ninth
`kinds.*` key, because the eight describe what a kind *is* and none of that
changes when the same kind is kept somewhere else.

`sd config` is the one resolution home for a plugin's settings, and the keys
are **declared in the manifest** rather than free-form. The surface it
replaces -- `pack.py config` -- already refused an unknown key and printed a
sentence of help per key, so a generic store would have been a regression
wearing the clothes of a simplification.

`sd plugin add` is the only way a plugin becomes known to this machine. There
is no disk scanning: the backbone never goes looking for manifests, because a
surface that discovers plugins by walking the filesystem is a surface that
loads whatever someone drops in the right directory. Registration is an
explicit act with a path in it.

What `add` validates was deliberately narrow at 6b-1 -- `prefix` and
`dashboard.tile`, the two keys anything read then -- and step 8-i widened it to
`kinds`, `issues` and `vendor`, in this reader rather than in a second one.
Enforcement is **generic**: the backbone checks that a kind is well formed and
internally consistent, and never learns what a `score` or a `tip` is. The
closed 8-key vocabulary is `KIND_KEYS` below, and any change to it is a
decision record, never a quiet commit.

`sd plugin lock` writes the `sd-plugin.lock` the layout has always named and
nothing has ever produced. It pins two things: the manifest's own bytes, and
the content of each declared `vendor.*` path. The manifest half is the one
6b-6 asked for -- a registered plugin's declared tabs and actions are "pinned"
today only in the sense that the page cannot send them, and nothing notices if
the manifest itself changes under a registration.

**The registry stores a path, not a copy of the manifest.** Registration
decides exactly one fact -- that this checkout is a plugin of this machine --
and that fact is the path. Everything else lives in the manifest and is read
from it at use time, because a manifest copied into the machine config is
committed derived state, and the plugin repository would go on editing the
original while every reader saw the snapshot. That is the staleness this pack
exists to stop doing (critique 3), and it does not become acceptable for being
small.

The cost is real and accepted: `list` opens every registered manifest, and a
plugin whose checkout has been moved or deleted reports as unreadable instead
of quietly listing stale values. Reporting it is the point -- a registry
pointing at nothing is a fact worth seeing.

Exit 0 when the verb did what it says, 1 when it refused, 2 when the
invocation was wrong.

The verbs live in the `sd_main_*` modules beside this one (pack sd:11310);
`bin/sd` sets the path and runs `piped_main`.
"""

from __future__ import annotations

import argparse
import contextlib as contextlib
import hashlib as hashlib
import json as json
import math as math
import os
import pathlib
import queue as queue
import re as re
import shlex as shlex
import signal as signal
import sqlite3 as sqlite3
import subprocess as subprocess
import sys
import threading as threading
import time as time
from collections.abc import Callable as Callable
from collections.abc import Iterator as Iterator
from importlib import import_module
from types import ModuleType
from typing import Any as Any

import sd_ci
import sd_codex
import sd_controls
import sd_db_verbs
import sd_fleet
import sd_gate_slots
import sd_handoff_rows
import sd_lib
import sd_notify
import sd_operations
import sd_plugin_new
import sd_repo_detect as sd_repo_detect
import sd_repo_policy as sd_repo_policy
import sd_restore
import sd_shadow
import sd_work
import sd_writing
from sd_main_base import CORE_SETTINGS as CORE_SETTINGS
from sd_main_base import KIND_KEYS as KIND_KEYS
from sd_main_base import LOCK_NAME, MANIFEST_NAME, Refusal, UsageError
from sd_main_config import config_get, config_list, config_set, config_unset
from sd_main_config import declared_config as declared_config
from sd_main_config import resolve_kind as resolve_kind
from sd_main_config import status_filter as status_filter
from sd_main_config import write_row as write_row
from sd_main_gate import cmd_gate, repo_detect
from sd_main_gate import gate_check as gate_check
from sd_main_manifest import MANIFEST_KEYS as MANIFEST_KEYS
from sd_main_manifest import inside as inside
from sd_main_manifest import read_manifest as read_manifest
from sd_main_plugin import CHECKOUT as CHECKOUT
from sd_main_plugin import GIT_SECONDS as GIT_SECONDS
from sd_main_plugin import ROOT_READ_SECONDS as ROOT_READ_SECONDS
from sd_main_plugin import (
    add,
    plugin_api,
    plugin_list,
    plugin_lock,
    plugin_remove,
    plugin_update,
    registry,
)
from sd_main_plugin import asked as asked
from sd_main_plugin import describe as describe
from sd_main_plugin import described as described
from sd_main_plugin import digest as digest
from sd_main_plugin import dropped as dropped
from sd_main_plugin import module as plugin_module
from sd_main_plugin import plugin_git as plugin_git
from sd_main_plugin import registered as registered
from sd_main_plugin import roll_back as roll_back
from sd_main_plugin import root_read_seconds as root_read_seconds
from sd_main_plugin import scan as scan
from sd_main_plugin import setting_keys as setting_keys
from sd_main_plugin import settings as settings
from sd_main_plugin import update_checkout as update_checkout
from sd_main_plugin import write_config as write_config
from sd_main_sections import PLACEHOLDER as PLACEHOLDER
from sd_main_sections import edit_section as edit_section
from sd_main_sections import edit_sections as edit_sections
from sd_main_sections import note_heading_lines as note_heading_lines
from sd_main_sections import render_value as render_value
from sd_main_store import (
    Pair,
    store_add,
    store_get,
    store_import,
    store_list,
    store_set,
    store_set_section,
)
from sd_main_store import fill_sections as fill_sections
from sd_main_store import parse_sections as parse_sections
from sd_main_store import render_field as render_field


def shipped(prefix: str, name: str) -> ModuleType:
    """`name` from the plugin registered as `prefix`, or the refusal that names the plugin (sd:16812)."""
    try:
        return plugin_module(prefix, name)
    except ImportError as error:
        raise Refusal(str(error)) from error


def add_skill_verbs(trying: Any) -> None:
    """The `sd skill` verbs the skills plugin answers: every one but `scan` (sd:16812)."""
    sd_skill = shipped("skills", "sd_skill")
    skill_lister = trying.add_parser(
        "list",
        help="what each path names and what is in contrib/")
    skill_lister.add_argument(
        "--usage", action="store_true",
        help="print each skill's recorded uses beside its status")
    skill_lister.set_defaults(handler=sd_skill.skill_list)

    # Promotion and demotion file one task each and open nothing
    # themselves: no branch, no request against `main`, and no move in this
    # checkout. Criterion 27: the library files the task, never the dashboard.
    # The task queues no runner build (system sd:5477).
    promoter = trying.add_parser(
        "promote",
        help="file one task to move a contrib/ skill onto a path")
    promoter.add_argument("name", help="a directory under contrib/")
    promoter.add_argument(
        "--path", required=True,
        help="which path names it once installed: research, development or act")
    promoter.set_defaults(handler=sd_skill.skill_promote)

    demoter = trying.add_parser(
        "demote",
        help="file one task to move a skill back to contrib/")
    demoter.add_argument("name", help="a directory under skills/")
    demoter.set_defaults(handler=sd_skill.skill_demote)
    for skill_parser in (skill_lister, promoter, demoter):
        skill_parser.add_argument("--json", action="store_true")
        if skill_parser is not skill_lister:
            skill_parser.add_argument("--if-revision")
    sd_skill.register_extra(trying)


def build_parser(argv: list[str] | None = None) -> argparse.ArgumentParser:
    """The command line of `sd`. A plugin's verbs join it only when `argv` names their group: another verb loads no
    plugin code, and with no `argv` the parser holds the core's own verbs."""
    named = argv or []
    parser = argparse.ArgumentParser(prog="sd", description=__doc__.splitlines()[0],
                                     epilog="Exit codes: 0 done, 1 refused, 2 usage.")
    sd_lib.directory_option(parser)
    groups = parser.add_subparsers(dest="group", required=True)

    plugin = groups.add_parser("plugin", help="register, update, remove and list plugins")
    verbs = plugin.add_subparsers(dest="verb", required=True)

    adder = verbs.add_parser("add", help=f"register the plugin whose {MANIFEST_NAME} is at PATH, or turn on the built-in one PATH names")
    adder.add_argument("path", help=f"plugin checkout, or the {MANIFEST_NAME} itself")
    adder.set_defaults(handler=add)

    starter = verbs.add_parser("new", help="write a starter plugin at PATH: a manifest and one dashboard page")
    starter.add_argument("path", help="the folder to make; it must not hold anything yet")
    starter.add_argument("--prefix", help="2 to 8 lower-case letters; default: the folder's name")
    starter.add_argument("--name", help="what the plugin is called; default: the folder's name")
    starter.set_defaults(handler=sd_plugin_new.plugin_new)

    lister = verbs.add_parser("list", help="list registered plugins")
    lister.add_argument("--json", action="store_true", help="machine-readable")
    lister.set_defaults(handler=plugin_list)

    reader = verbs.add_parser("api", help="print a plugin page's API read as JSON, as the dashboard serves it, "
                              "without a browser session; read-only, hub only")
    reader.add_argument("path", help="the read's path, with any query, such as /api/<prefix>/rows")
    reader.set_defaults(handler=plugin_api)

    updater = verbs.add_parser("update", help="move a plugin's checkout to a new commit; every plugin in it moves")
    updater.add_argument("name", nargs="?", help="a prefix or a registered root (default: every checkout once)")
    updater.add_argument("--commit", help="pin the checkout, detached, at this commit "
                         "(default: fast-forward its branch to the upstream)")
    updater.set_defaults(handler=plugin_update)

    remover = verbs.add_parser("remove", help="drop a registration; asks before deleting its settings")
    remover.add_argument("name", help="a prefix or a registered root")
    remover.set_defaults(handler=plugin_remove)

    locker = verbs.add_parser("lock", help=f"pin the manifest and vendored content in {LOCK_NAME}")
    locker.add_argument("path", nargs="?", default=".",
                        help=f"plugin checkout, or the {MANIFEST_NAME} itself (default: .)")
    locker.add_argument("--check", action="store_true",
                        help="refuse if the checkout has drifted from its lock; write nothing")
    locker.set_defaults(handler=plugin_lock)

    store = groups.add_parser("store", help="read and write the notes a plugin's kinds hold")
    kept = store.add_subparsers(dest="verb", required=True)

    notes = kept.add_parser("list", help="every note of one kind")
    notes.add_argument("kind", help="<prefix>.<kind>, as `sd plugin list` reports it")
    notes.add_argument("--status", help="only notes whose `status` is this")
    notes.add_argument("--full", action="store_true",
                       help="each note's whole body as well as its fields")
    notes.add_argument("--json", action="store_true", help="machine-readable")
    notes.set_defaults(handler=store_list)

    note = kept.add_parser("get", help="one note: its fields and its whole body")
    note.add_argument("kind", help="<prefix>.<kind>, as `sd plugin list` reports it")
    note.add_argument("title", help="the note's title, without the .md")
    note.add_argument("--section", metavar="NAME",
                      help="print only this `## ` section's text -- the read"
                           " half of a read-edit-write that `set-section`"
                           " writes back. A declared section the note does not"
                           " carry reads as empty. With --json, the text and"
                           " the revision it was read at")
    note.add_argument("--field", metavar="NAME",
                      help="print only this field's value; `body` prints the whole body"
                           " exactly as stored, the line a routine's job runs")
    note.add_argument("--json", action="store_true", help="machine-readable")
    note.set_defaults(handler=store_get)

    brought = kept.add_parser("import", help="rows from <DIR>/<title>/SKILL.md files, each written once")
    brought.add_argument("kind", help="<prefix>.<kind>, as `sd plugin list` reports it")
    brought.add_argument("dir", help="the folder whose subfolders each hold one SKILL.md")
    brought.set_defaults(handler=store_import)

    made = kept.add_parser("add", help="a new note, rendered from the kind's template")
    made.add_argument("kind", help="<prefix>.<kind>, as `sd plugin list` reports it")
    made.add_argument("title", help="the note's title; becomes <title>.md")
    made.add_argument("--field", dest="field", action=Pair, const=False,
                      metavar="NAME=VALUE",
                      help="a declared field's value; repeatable."
                           " `NAME+=VALUE`, repeated, builds a list instead")
    made.add_argument("--field-file", dest="field", action=Pair, const=True,
                      metavar="NAME=PATH",
                      help="the same, with the value read from a file --"
                           " use this whenever the text carries backticks,"
                           " which a shell would run. `NAME+=PATH` appends to"
                           " a list, exactly as `--field` does")
    made.add_argument("--section", dest="section", action=Pair, const=False,
                      metavar="NAME=TEXT",
                      help="text for one of the template's `## ` sections; repeatable")
    made.add_argument("--section-file", dest="section", action=Pair, const=True,
                      metavar="NAME=PATH",
                      help="the same, with the text read from a file, and for"
                           " the same reason")
    made.add_argument("--body-file", metavar="PATH",
                      help="the whole body from a file, or stdin for `-`, verbatim:"
                           " no template and no `## ` sections")
    made.set_defaults(handler=store_add)

    # No `--force`. `human-only` is the whole reason this verb refuses, and a
    # flag that lifts the refusal would make the key decorative. `--approval`
    # names a decision the operator already made on the dashboard (sd:14364).
    edit = kept.add_parser(
        "set", help="fields and `## ` sections of one note, edited by the line")
    edit.add_argument("kind", help="<prefix>.<kind>, as `sd plugin list` reports it")
    edit.add_argument("title", help="the note's title, without the .md")
    # Optional, because `--field` is the spelling that repeats. Kept as the
    # one-field shorthand rather than dropped: it is what every existing caller
    # types, and a flag-only form would have made the common case the verbose
    # one. The handler refuses a lone `FIELD` with no `VALUE`, which argparse
    # cannot state as a constraint across two `nargs="?"` positionals.
    edit.add_argument("field", nargs="?", help="a field the kind declares")
    edit.add_argument("value", nargs="?", help="the new value")
    # `dest="fields"`, not `"field"`: the positional above already holds that
    # name, and letting them share one would make the shorthand and the flag
    # overwrite each other instead of being refused as a mix.
    edit.add_argument("--field", dest="fields", action=Pair, const=False,
                      metavar="NAME=VALUE",
                      help="a declared field's new value; repeatable, and"
                           " applied with every --section in one atomic write")
    edit.add_argument("--field-file", dest="fields", action=Pair, const=True,
                      metavar="NAME=PATH",
                      help="the same, with the value read from a file -- use"
                           " this whenever the text carries backticks, which a"
                           " shell would run")
    edit.add_argument("--section", dest="section", action=Pair, const=False,
                      metavar="NAME=TEXT",
                      help="a declared section's new text, written in the same"
                           " atomic write as the fields above; repeatable")
    edit.add_argument("--section-file", dest="section", action=Pair, const=True,
                      metavar="NAME=PATH",
                      help="the same, with the text read from a file")
    edit.add_argument("--body-file", metavar="PATH",
                      help="the new whole body from a file, or stdin for `-`, verbatim,"
                           " as `add --body-file` takes it; not with --section")
    edit.add_argument("--revision", metavar="REV",
                      help="the revision `get --json` reported when the editor"
                           " read the note; a write since then refuses the edit"
                           " instead of erasing it")
    edit.add_argument("--approval", type=int, metavar="NOTE",
                      help="the question note the operator answered `Approve` on the"
                           " dashboard, for a `human-only` status; TITLE is then the"
                           " item ids, as `4591,4592`. The question lists them, one"
                           " `Move to STAGE: ID@REV, ID@REV` line per stage, REV the"
                           " first 16 hex digits of the revision `get --json` reports;"
                           " file the question on an item it does not list, as a note"
                           " on a row changes its revision")
    edit.set_defaults(handler=store_set)

    # Still a sibling verb, though `set` now takes `--section` too. The two
    # positionals are the point: a note whose sections change and whose
    # frontmatter does not has no `FIELD VALUE` to give, and `set`'s optional
    # pair would sit there as two arguments this call never has a use for.
    part = kept.add_parser(
        "set-section", help="one or more `## ` sections of one note, edited by the line")
    part.add_argument("kind", help="<prefix>.<kind>, as `sd plugin list` reports it")
    part.add_argument("title", help="the note's title, without the .md")
    # No `required=True`: argparse checks that per action, not per dest, so a
    # call giving only `--section-file` would be told `--section` is missing.
    # The handler refuses an empty set instead.
    part.add_argument("--section", dest="section", action=Pair, const=False,
                      metavar="NAME=TEXT",
                      help="a declared section's new text, replacing what the"
                           " note holds under that heading; repeatable, and"
                           " applied in one atomic write")
    part.add_argument("--section-file", dest="section", action=Pair, const=True,
                      metavar="NAME=PATH",
                      help="the same, with the text read from a file -- use"
                           " this whenever the text carries backticks, which a"
                           " shell would run")
    part.add_argument("--revision", metavar="REV",
                      help="the revision `get --json` reported when the editor"
                           " read the note; a write since then refuses the edit"
                           " instead of erasing it")
    part.set_defaults(handler=store_set_section)
    config = groups.add_parser("config", help="read and write declared core or plugin settings")
    setting_verbs = config.add_subparsers(dest="verb", required=True)

    getter = setting_verbs.add_parser("get", help="print one setting, or refuse with the remedy")
    getter.add_argument("key", help="<prefix>.<key>")
    getter.set_defaults(handler=config_get)

    setter = setting_verbs.add_parser("set", help="set one declared setting")
    setter.add_argument("key", help="<prefix>.<key>")
    setter.add_argument("value")
    setter.set_defaults(handler=config_set)

    unsetter = setting_verbs.add_parser("unset", help="remove one setting")
    unsetter.add_argument("key", help="<prefix>.<key>")
    unset_store = unsetter.add_mutually_exclusive_group()
    unset_store.add_argument("--shared", action="store_true",
                             help="the workflow database row alone, a removed plugin's too; this machine's line stays")
    unset_store.add_argument("--local", action="store_true",
                             help="this machine's line alone; the workflow database row stays")
    unsetter.set_defaults(handler=config_unset)

    listing = setting_verbs.add_parser("list", help="every key one plugin declares")
    listing.add_argument("prefix", help="a registered plugin prefix")
    listing.add_argument("--json", action="store_true", help="machine-readable")
    listing.set_defaults(handler=config_list)

    notifier = groups.add_parser(
        "notify", help="send the operator one message through each plugin channel, and record it",
        description="Hand one message to every channel a registered plugin declares, and record what each said; "
                    "Activity lists it. Exit 1 when no channel took it.")
    notifier.add_argument("title")
    notifier.add_argument("body", nargs="?", default="")
    notifier.add_argument("--key", help="send once: a key that went out before sends nothing")
    notifier.set_defaults(handler=sd_notify.notify_verb)

    shadow = groups.add_parser(
        "shadow",
        help="the tracker's open work, mirrored as local rows")
    shadowing = shadow.add_subparsers(dest="verb", required=True)
    syncer = shadowing.add_parser(
        "sync", help="collect the tracker's open issues and write shadow rows",
        description=(
            "Collect each tracker's open issues and write shadow rows. "
            "Exit 0 on success, 1 when --strict finds a window not fully covered, "
            f"{sd_shadow.EXIT_HUB_ONLY} on a satellite (run it on the hub), and "
            f"{sd_shadow.EXIT_BUSY} while another shadow sync holds the lock (retry when it finishes)."))
    syncer.add_argument(
        "--strict", action="store_true",
        help="exit non-zero when the requested window is not fully covered")
    syncer.add_argument("--since", type=sd_shadow.timestamp, help="inclusive recovery start, with timezone")
    syncer.add_argument("--until", type=sd_shadow.timestamp, help="inclusive recovery end, with timezone; no future times")
    syncer.add_argument("--max-requests", type=sd_shadow.positive_requests, help="positive request budget (library default when omitted)")
    syncer.add_argument("--max-seconds", type=sd_shadow.positive_seconds, help="positive finite time budget (library default when omitted)")
    syncer.set_defaults(handler=sd_shadow.shadow_sync)

    skill = groups.add_parser(
        "skill",
        help="skills: list, promote, demote, review and intake")
    trying = skill.add_subparsers(dest="verb", required=True)

    # Without the plugin, `sd skill` alone and its help still show `scan`, and say why the others are not there.
    if named[:1] == ["skill"] and named[1:2] != ["scan"]:
        try:
            add_skill_verbs(trying)
        except Refusal as refusal:
            if named[1:2] not in ([], ["-h"], ["--help"]):
                raise
            skill.epilog = f"Only scan is here: {refusal}."

    # The nightly. It lives under `skill` and not at the top level because
    # what it produces is each skill's use count, which `sd skill list` shows.
    scanner = trying.add_parser(
        "scan",
        help="read ~/.codex/sessions and write the Codex surface's skill_use rows")
    scanner.add_argument(
        "--all", action="store_true",
        help="ignore the cursor and re-read every transcript")
    scanner.add_argument(
        "--dry-run", action="store_true",
        help="write the rows but leave the cursor where it is")
    scanner.add_argument("--json", action="store_true", help="machine-readable")
    scanner.set_defaults(handler=sd_codex.skill_scan)

    restore = groups.add_parser(
        "restore",
        help="settle a restored database before dispatch resumes")
    settling = restore.add_subparsers(dest="verb", required=True)

    resumer = settling.add_parser(
        "resume",
        help="mark the restore reconciled, naming what was blocked and what is frozen")
    resumer.set_defaults(handler=sd_restore.resume)

    gate = groups.add_parser("gate", help="the machine-wide gate queue: run a command in it, or show it; "
                                 "post the local gate at a commit")
    gating = gate.add_subparsers(dest="command_name", required=True)
    sd_gate_slots.add_gate_verbs(gating)
    poster = gating.add_parser("post", help="run sd-check at a commit and post sd/local-gate there, "
                               "for a merge path that is not sd-ship merge")
    poster.add_argument("--head", required=True, metavar="SHA", help="the commit to check and post to")
    poster.add_argument("--base", metavar="BRANCH",
                        help="the PR's target branch, for a docs-only scope (default: none, so every check runs)")
    poster.add_argument("--slot-timeout", type=sd_lib.slot_bound_seconds, metavar="SECONDS",
                        help="wait at most this long for a gate slot, then exit "
                             f"{sd_gate_slots.RUN_NO_SLOT} with no status posted and no check run but a precheck, "
                             "which runs before the wait; a slot once held keeps the check to its end "
                             f"(whole seconds, 1 to {sd_lib.GATE_SLOT_SECONDS}; default: {sd_lib.GATE_SLOT_SECONDS}, "
                             "and a wait that long posts failure)")
    checker = gating.add_parser("check", help="run the local gate's check at HEAD and record a pass, "
                                "so prepare's gate and the merge gate reuse it at that head")
    checker.add_argument("--base", metavar="BRANCH", default="main",
                         help="the branch the pull request targets, as prepare's gate compares (default: main)")
    checker.add_argument("--database", type=pathlib.Path, help="the workflow database (default: this machine's)")
    gate.set_defaults(handler=cmd_gate)

    repo = groups.add_parser("repo", help="a repository's policy, read from its own files")
    repo_verbs = repo.add_subparsers(dest="verb", required=True)
    detector = repo_verbs.add_parser("detect", help="print the policy this repository's files propose beside "
                                     "the effective one; writes nothing")
    detector.set_defaults(handler=repo_detect)

    # `sd db` runs ahead of this parser (`main`), so the verbs keep the usage text,
    # arguments and exit codes they had under their old entrypoint (sd:11278). Listed for `sd --help`.
    db = groups.add_parser("db", add_help=False, help="the workflow database's verbs; `sd db help` lists them")
    db.add_argument("argv", nargs=argparse.REMAINDER)
    db.set_defaults(handler=lambda args: sd_db_verbs.dispatch_verb(args.argv))
    # The folded verbs run ahead of this parser too (sd:13597). `sd --help`
    # lists only `note`, which it listed before: the help stays within its
    # line budget (tests/test_bin_help.py); `sd VERB --help` prints each.
    folded = groups.add_parser("note", add_help=False, help=FOLDED_VERBS["note"][1])
    folded.add_argument("argv", nargs=argparse.REMAINDER)

    sd_work.register(groups, kept)
    sd_writing.register(groups)
    sd_operations.register(groups)
    sd_controls.register(groups)
    sd_fleet.register_fleet(groups)
    sd_ci.register_ci(groups)
    if named[:1] == ["votes"]:
        shipped("hoa", "sd_votes").register_votes(groups)
    else:
        groups.add_parser("votes", help="board votes: add, edit, list, show or import")
    return parser


def follow_and_rerun(mismatch) -> None:
    """On a satellite the hub refuses, follow its pins once and run this command again (sd:4748).

    The follow is the system checkout's `repo-sync.sh follow`, found under
    the registered plugin roots; no setting names it. Returns when the
    refusal is to stand, as `sd_db.follow.attempt` decides.
    """
    sd_handoff_rows.library()
    from sd_db import follow  # noqa: PLC0415 - after the helper

    follow.attempt(mismatch, registry(sd_lib.machine_config()))


def leading_directory(argv: list[str]) -> tuple[str | None, list[str]]:
    """`-C DIR` as the line's first option, and the rest (sd:11273).

    First only: a note's text after the verb is never read as a directory.
    """
    if argv[:1] == ["-C"]:
        return (argv[1] if len(argv) > 1 else ""), argv[2:]
    if argv[:1] and argv[0].startswith("-C"):
        return argv[0][2:], argv[1:]
    return None, argv


def database_verb(directory: str | None, argv: list[str]) -> int:
    """`sd [-C DIR] db VERB ...`: the database verbs, ahead of the parser (sd:11278).

    The verbs parse their own arguments, so `-h` after one prints their usage,
    and no mismatch follow is armed: their old entrypoint armed none.
    """
    if directory is not None:
        try:
            sd_lib.enter_directory(directory, error=UsageError)
        except UsageError as error:
            print(f"sd: {error}", file=sys.stderr)
            return 2
    return sd_db_verbs.dispatch_verb(argv)


#: The verbs that were commands of their own, ahead of the parser as `db` is
#: (sd:13597): each module's entry parses its own arguments and prints what
#: the old `bin/sd-<verb>` printed. The old names but `note`'s are shims that run these.
#: Each import names its module in a literal: the test selector reads no
#: name held in a variable, and skipped the verbs' tests (lane review of build/sd-3780).
FOLDED_VERBS = {
    "note": (
        lambda: import_module("sd_note_cli").main,
        "write, list and resolve an item's action notes"),
    "rules": (
        lambda: import_module("sd_rules_cli").run_rules_for,
        "print the live registry rows in scope for a file"),
    "size-report": (
        lambda: import_module("sd_size_report_cli").run_size_report,
        "report the size of bin/ as a trend, never a gate"),
    "pr-state": (
        lambda: import_module("sd_pr_state_cli").main,
        "live pull-request state for this repository; reads only"),
    "skill-adopt": (
        lambda: shipped("skills", "sd_skill_adopt_cli").main,
        "adopt an outside skill through screen, lint and provenance"),
    "status": (
        lambda: import_module("sd_status_cli").main,
        "where this repository stands, and the next actions; reads only"),
}


#: The folded verbs that follow the hub's pins and run again on a build
#: mismatch (sd:4748): `note`, which had the follow as an `sd` group and does
#: one thing per run. `status` reads the hub once per section and reports a
#: refused read as a gap, so armed it started one failed follow per read.
FOLLOWS = frozenset({"note"})


def folded_verb(directory: str | None, verb: str, argv: list[str], *, from_line: bool = False) -> int:
    """`sd [-C DIR] VERB ...` for a verb in `FOLDED_VERBS`, run from DIR.

    DIR goes to the verb's own parser as its `-C`, exactly as typed: that
    parser alone checks it (`sd_lib.enter_directory`: no `..`, `~`
    expanded, not empty) and enters it, and a second `-C` after the verb
    meets `sd_lib.DirectoryAction` and is refused. Nothing here rewrites
    DIR: an absolute form collapsed `..` ahead of that check (review of
    build/sd-3780, round 3).

    A follow re-runs `sys.argv` from DIR, so the re-run names none, as
    `main` does for its own verbs. Only a verb `FOLLOWS` names arms the
    follow; the others stay as their old commands were, with none.
    """
    if verb in FOLLOWS:
        if from_line:
            # `sd note -C DIR`: the verb's own DIR is dropped too.
            sys.argv[1:] = [verb, *leading_directory(argv)[1]]
        sd_lib.on_mismatch = follow_and_rerun
    if directory is not None:
        argv = ["-C", directory, *argv]
    entry, _summary = FOLDED_VERBS[verb]
    try:
        run = entry()
    except Refusal as refusal:
        print(f"sd: {refusal}", file=sys.stderr)
        return 1
    try:
        return int(run(argv))
    except SystemExit as stop:
        # A usage error, or `--help`: an exit status, as `main` returns one for its own parser.
        if stop.code is None or isinstance(stop.code, int):
            return stop.code or 0
        print(stop.code, file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    from_line = argv is None
    if argv is None:
        # A follow re-runs `sys.argv` from DIR: a relative script path would resolve there.
        sys.argv[0] = os.path.abspath(sys.argv[0])
        argv = sys.argv[1:]
    directory, argv = leading_directory(argv)
    if argv[:1] == ["db"]:
        return database_verb(directory, argv[1:])
    if argv and argv[0] in FOLDED_VERBS:
        return folded_verb(directory, argv[0], argv[1:], from_line=from_line)
    try:
        parser = build_parser(argv)
        # The shared command parser owns every option, including leading flags.
        args = parser.parse_args(argv)
        if args.chdir is not None:
            parser.error("-C: give it once, as the first option")
        if directory is not None:
            try:
                sd_lib.enter_directory(directory, error=UsageError)
            except UsageError as error:
                parser.error(str(error))
    except Refusal as refusal:
        print(f"sd: {refusal}", file=sys.stderr)
        return 1
    except SystemExit as exit_code:
        return 2 if exit_code.code else 0
    if from_line and directory is not None:
        # A follow re-runs `sys.argv` from here: a relative DIR would resolve twice.
        sys.argv[1:] = argv
    # Only this entrypoint: its verbs run again from their start, and the
    # follow's child and the re-run both carry the marker that stops a loop.
    sd_lib.on_mismatch = follow_and_rerun
    try:
        return int(args.handler(args))
    # The skills plugin's own refusal comes last: its module is loaded only for its verbs.
    except (Refusal, sd_lib.ConfigError, sd_restore.RestoreRefusal, sd_codex.CodexRefusal, sd_handoff_rows.RowsRefusal,
            sd_work.WorkRefusal, getattr(sys.modules.get("sd_skill"), "SkillRefusal", Refusal)) as refusal:
        print(f"sd: {refusal}", file=sys.stderr)
        return 1
    except UsageError as error:
        print(f"sd: {error}", file=sys.stderr)
        return 2


def piped_main() -> int:
    """`main`, and its output flushed; a reader that closed the pipe (`sd ... | head`) ends it quietly (sd:10987).

    Stdout goes to devnull so the exit flush raises no second time, and 141 is the status a shell reads
    for a process SIGPIPE killed. A write the handler had not reached stays undone, as `head` asked.
    """
    try:
        code = main()
        sys.stdout.flush()
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 141
    return code




