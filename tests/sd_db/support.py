"""Fixtures the migration tests build on: a git repository and a vault.

`sd_db.testing` is the harness both repositories import and it doubles the
*outside world* -- GitHub, launchd, a home directory. These are neither: they
are small sources this repository's own migrations read, built here because
nothing outside this suite has a use for them.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sd_db import schema, upsert_item
from sd_db.sources.frontmatter import read as read_frontmatter
from sd_db.sources.vault import NOT_FIELDS, SOURCE

#: The pack checkout this suite runs from.
PACK = Path(__file__).resolve().parents[2]
#: The folder that holds `sd_db`, `_build.py` and `pyproject.toml`: system's
#: `local-sd-db` before the move (sd:3278).
LIB = PACK / "lib"
#: The entrypoint whose `db` group runs the database verbs (sd:3285, sd:11278).
SD = PACK / "bin" / "sd"


def isolated_lanes(environment: dict[str, str], root: Path) -> dict[str, str]:
    """`environment` for a test that runs the backup verb: the nightly prune removes old lane logs under the
    lane root, so the root is the test's own `root/lanes`, never an inherited `SD_LANE_ROOT` or
    `XDG_STATE_HOME` (review of build/sd-3758)."""
    isolated = {key: value for key, value in environment.items() if key != "XDG_STATE_HOME"}
    isolated["SD_LANE_ROOT"] = str(Path(root) / "lanes")
    return isolated


def sd_db_argv(*args: str) -> list[str]:
    """`bin/sd db` under this interpreter: its shebang's `python3` may be too old."""
    return [sys.executable, str(SD), "db", *args]

PRD = """\
---
title: {title}
status: {status}
created: {created}
---

# PRD — {title}

## Problem

{body}
"""


def git(root: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True, text=True, check=True,
    )
    return done.stdout.strip()


def repository(root: Path, *, bare: Path | None = None) -> Path:
    """A git checkout with an identity, and an origin when one is asked for."""
    root.mkdir(parents=True, exist_ok=True)
    git(root.parent, "init", "-q", "-b", "main", root.name)
    git(root, "config", "user.email", "fixture@example.invalid")
    git(root, "config", "user.name", "Fixture")
    (root / "README.md").write_text("fixture\n", encoding="utf-8")
    git(root, "add", "README.md")
    git(root, "commit", "-qm", "first")
    if bare is not None:
        subprocess.run(
            ["git", "init", "-q", "--bare", str(bare)], check=True, capture_output=True
        )
        git(root, "remote", "add", "origin", str(bare))
        git(root, "push", "-q", "-u", "origin", "main")
    return root


def write_item(
    root: Path,
    slug: str,
    *,
    title: str = "an item",
    status: str = "planning",
    created: str = "2026-07-01",
    body: str = "the problem.",
) -> Path:
    path = root / "docs" / "work" / slug / "prd.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        PRD.format(title=title, status=status, created=created, body=body),
        encoding="utf-8",
    )
    return path


#: A stand-in for the pack's `lib/sd_pack/sd_lib.py`; nothing reads its contents.
PACK_LIBRARY = '''"""A stand-in for the pack's `lib/sd_pack/sd_lib.py`."""
'''


def pack(
    home: Path,
    *,
    checkout: Path | None = None,
    commit: str = "47d41245a4701dea7a1e3623978c4af2d065c03f",
    library: str | None = PACK_LIBRARY,
    receipt: bool = True,
) -> Path:
    """An installed pack, as the pack's own installer leaves one.

    The receipt under the state home naming a checkout and a commit, and that
    checkout carrying `lib/sd_pack/sd_lib.py`.

    `library=None` leaves the checkout with no `lib/sd_pack/sd_lib.py`;
    `receipt=False` leaves the machine with no installed pack at all.
    """
    target = Path(checkout) if checkout else home / "pack"
    if library is not None:
        (target / "bin").mkdir(parents=True, exist_ok=True)
        (target / "lib" / "sd_pack").mkdir(parents=True, exist_ok=True)
        (target / "lib" / "sd_pack" / "sd_lib.py").write_text(library, encoding="utf-8")
    path = home / ".local/state/sd-ai-command-pack/installed.json"
    if receipt:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "schema": 1,
                    "checkout": str(target),
                    "commit": commit,
                    "branch": "main",
                    "dirty": False,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    return target


def commit(root: Path, message: str = "an item") -> str:
    git(root, "add", "-A")
    git(root, "commit", "-qm", message)
    return git(root, "rev-parse", "HEAD")


def push(root: Path, branch: str = "main") -> None:
    git(root, "push", "-q", "origin", branch)


NOTE = """\
---
contexts:
  - Personal
content-type: {kind}
status: {stage}
dateCreated: {created}
description: "{description}"
tags:
  - {kind}
---

# {title}

{body}
"""


#: The writing pack's `workflow` maps, as its manifest declares them (sd:1425).
BLOG_IDEA = {"inbox": "planning", "accepted": "ready", "drafting": "in_progress",
             "published": "done", "declined": "done"}
TOPIC = {"candidate": "planning", "active": "in_progress", "parked": "blocked",
         "retired": "done"}


def plugin_entry(prefix="sdw", workflow=None, **extra):
    """One `sd plugin list --json` entry, as the pack's `describe` builds it.

    `workflow=None` declares both writing kinds; `{}` declares none.
    """
    found = {
        "root": f"/plugins/{prefix}",
        "readable": True,
        "prefix": prefix,
        "store": {"driver": "db"},
        **extra,
    }
    if workflow is None:
        workflow = {"blog-idea": {"status": dict(BLOG_IDEA)}, "topic": {"status": dict(TOPIC)}}
    if workflow:
        found["workflow"] = workflow
    return found


def vault(root: Path, *, ideas: dict[str, str], topics: dict[str, str]) -> Path:
    """A vault with the two bases requirement 2 migrates. `{name: stage}`."""
    for base, kind, entries in (
        ("System/Databases/Blog Ideas", "blog-idea", ideas),
        ("System/Databases/Topics", "topic", topics),
    ):
        directory = root / base
        directory.mkdir(parents=True, exist_ok=True)
        for name, stage in entries.items():
            (directory / f"{name}.md").write_text(
                NOTE.format(
                    kind=kind,
                    stage=stage,
                    created="2026-06-15",
                    description=f"{name}, at {stage}",
                    title=name,
                    body=f"the {kind} body of {name}.",
                ),
                encoding="utf-8",
            )
    return root


def land_vault(db, root: Path) -> None:
    """Rows for the notes `vault()` wrote: the shape the removed vault import landed (sd:4627).

    Kind `idea`, `source` `vault`, the plugin kind in `fields.kind`, the ladder
    word in `stage`, `path` and the identity under the vault root.
    """
    for kind, base, stages in (("blog-idea", "System/Databases/Blog Ideas", BLOG_IDEA),
                               ("topic", "System/Databases/Topics", TOPIC)):
        for path in sorted((root / base).rglob("*.md")):
            matter, body = read_frontmatter(path.read_text(encoding="utf-8"))
            stage = str(matter["status"]).strip()
            relative = path.relative_to(root).as_posix()
            upsert_item(db, source=SOURCE, external_id=f"{kind}:{relative}", kind="idea",
                        title=str(matter.get("title") or path.stem).strip(), status=stages[stage],
                        who="test", created_at=str(matter.get("dateCreated") or "").strip() or None,
                        path=relative, stage=stage, fields={**{str(key): value for key, value in matter.items()
                                                                if str(key) not in NOT_FIELDS}, "kind": kind},
                        body={"markdown": body})


class TempRootCase(unittest.TestCase):
    """A temp root per test, and `$OBSIDIAN_VAULT` naming a folder in it that does not exist.

    Nothing writes into the vault (sd:11254, sd:11255); the variable points
    inside the root so a write that tried would stay in it.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        patcher = patch.dict(os.environ, {"OBSIDIAN_VAULT": str(self.root / "no vault named")})
        patcher.start()
        self.addCleanup(patcher.stop)


def tables_through(version: int) -> set[str]:
    """The tables a store migrated to `version` holds, read from the migrations.

    Tests that stop at an older migration derive their expected tables here
    instead of keeping a hand list of the tables later migrations add
    (052 added `message` and broke such a list).
    """
    created: set[str] = set()
    for found, path in schema.migrations():
        if found <= version:
            text = path.read_text()
            created |= set(re.findall(r'CREATE TABLE(?: IF NOT EXISTS)?\s+"?(\w+)', text, re.I))
            created |= set(re.findall(r"^ALTER TABLE \w+ RENAME TO (\w+);$", text, re.M))
    # A table a later migration renamed holds its old name at `version` (054, pack sd:11274).
    moved = schema.renames(after=version)[0]
    return created & {next((old for old, new in moved.items() if new == table), table) for table in schema.TABLES}
