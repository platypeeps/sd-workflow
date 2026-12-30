"""The installer's two modes for a whole machine: `bin/sd_install.py --solo` and `--jobs on|off`.

Each takes the installer module itself, for the steps that stay there (`cmd_user`, `cmd_repo`, the receipt and the
homes). They live here so `sd_install.py` stays under its line pin (`OVERSIZED` in tests/test_code_health.py); the
name keeps this file on the installer's coverage surface, `bin/sd_install*.py`.
"""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

#: The tasks a new workflow database starts with: the first steps, so Tasks and `sd today` have something real to show.
FIRST_TASKS = ("Read the quick start: docs/quickstart.md in the sd checkout",
               "Register a repository: in the sd checkout, run python3 bin/sd_install.py --repo PATH",
               "Open Settings, Plugins in the dashboard and turn on or install what you need")


def jobs_mode(installer: Any, ctx: Any, state: str, out) -> int:
    """Turn the dispatcher's and the lane's launchd jobs on or off, run from the checkout `--user` installed."""
    if state not in ("on", "off") or ctx.sandboxed:
        print("error: --jobs needs on or off, and takes no --home: it loads into your own login session", file=out)
        return 2
    unattended = installer.sibling("sd_unattended")
    if state == "off":
        return unattended.turn_off(ctx.home, ctx.environ, out, dry_run=ctx.dry_run)
    recorded = installer.read_receipt(ctx.receipt).get("checkout")
    checkout = Path(recorded) if isinstance(recorded, str) and recorded else ctx.checkout
    return unattended.turn_on(checkout, ctx.home, installer.state_home(ctx.home, ctx.environ), ctx.environ, out,
                              dry_run=ctx.dry_run)


def first_tasks(installer: Any, ctx: Any, out) -> None:
    """File `FIRST_TASKS` in the database `--solo` just made; a task that does not file is named and the run goes on."""
    missed = 0
    for title in FIRST_TASKS:
        try:
            done = subprocess.run([sys.executable, str(ctx.checkout / "bin" / "sd"), "task", "add", title, "--priority", "3"],
                                  env=installer.home_environ(ctx), cwd=str(ctx.home), capture_output=True, text=True,
                                  timeout=60, check=False)
        except (OSError, subprocess.SubprocessError) as error:
            print(f"  warning: the first task {title!r} was not filed: {type(error).__name__}", file=out)
            missed += 1
            continue
        if done.returncode:
            print(f"  warning: the first task {title!r} was not filed: exit {done.returncode}", file=out)
            missed += 1
    filed = f"{len(FIRST_TASKS) - missed} of {len(FIRST_TASKS)}" if missed else str(len(FIRST_TASKS))
    print(f"filed {filed} first tasks; sd today lists them", file=out)


def _refusal(installer: Any, ctx: Any) -> str | None:
    """Why `--solo` stops before it writes anything, else None: an old Python, no git, no `sd_db`, a satellite, or a
    workflow database this checkout cannot use: one behind or ahead of its schema, or a file that is none. A migration
    is the operator's, after a backup, and never the installer's."""
    if sys.version_info < (3, 14):
        return (f"{sys.executable} is Python {sys.version_info.major}.{sys.version_info.minor}; sd needs 3.14 or "
                "newer as python3")
    if shutil.which("git", path=ctx.environ.get("PATH")) is None:
        return "git is not on PATH; install it, then run this again"
    imported = installer.sibling("sd_lib").import_sd_db()
    if imported.module is None:
        return str(imported.problem)
    from sd_db import hub  # noqa: PLC0415 - the copy the gateway resolved

    if hub.configured(ctx.home):
        return (f"{hub.config_path(ctx.home)} names a hub, so this machine is a satellite; --solo sets up a "
                "machine that stands alone")
    # One check for both forms (review of sd:15861): with a PATH the run goes through `--repo`, which reads the file's
    # presence and ends with 1, and the config and the closing lines were still written.
    from sd_db.errors import SchemaTooNew, SchemaTooOld  # noqa: PLC0415
    from sd_db.schema import SCHEMA_VERSION  # noqa: PLC0415

    path, found = _schema(installer, ctx)
    if isinstance(found, str):
        return f"{path} is not a workflow database: {found}"
    if found not in (0, SCHEMA_VERSION):
        return f"{path}: {(SchemaTooNew if found > SCHEMA_VERSION else SchemaTooOld)(found, SCHEMA_VERSION)}"
    return None


def _schema(installer: Any, ctx: Any) -> tuple[Path, int | str]:
    """Where the workflow database goes, and the schema version in the file there: 0 with no file, or with one that
    holds no schema. A text is why the file there is no database."""
    installer.sibling("sd_lib").import_sd_db()  # the gateway first, as for every sd_db import (`_refusal` read its answer)
    from sd_db.database import default_path, schema_version  # noqa: PLC0415 - the copy the gateway resolved

    path = default_path(ctx.home)
    if not path.exists():
        return path, 0
    try:
        with contextlib.closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as connection:
            return path, schema_version(connection)
    except sqlite3.Error as error:
        return path, str(error)


def _database(installer: Any, ctx: Any, repo: Path | None, out) -> None:
    """The workflow database, once `_refusal` let its file pass: where it is, or made now with its first tasks.

    By the schema version in the file, not by the file being there (sd:15861): a run that stopped after it made the
    file left one with no schema, which read as done and got no first task. Such a file is made whole as a missing
    one is. With a checkout named, `--repo` makes the database where there is no file and says where one is; a file
    with no schema it would refuse as an older store, so that one is made whole here, with no first task.
    """
    installer.sibling("sd_lib").import_sd_db()  # the gateway first, as for every sd_db import (`_refusal` read its answer)
    from sd_db.migrate import initialise  # noqa: PLC0415 - the copy the gateway resolved

    path, found = _schema(installer, ctx)
    if repo is not None and (found or not path.exists()):
        return
    if found:
        print(f"the workflow database is at {path}", file=out)
    elif ctx.dry_run:
        print(f"would create the workflow database at {path}", file=out)
    else:
        print(f"created the workflow database at {initialise(home=ctx.home).path}", file=out)
        if repo is None:
            first_tasks(installer, ctx, out)


def _starter(installer: Any, ctx: Any, out) -> None:
    """Turn every built-in part off on a new install (sd:16307): the machine config's `plugins_off` names each folder
    of `plugins/`.

    New means no workflow database and no machine config. A config with no off list says that every part is on, as Turn
    on takes an emptied list out, so a machine rebuilt from its old config keeps the parts it had. A run that stopped
    after this write finds its own list and leaves it.
    """
    lib, plugin = installer.sibling("sd_lib"), installer.sibling("sd_main_plugin")
    if _schema(installer, ctx)[1]:
        return
    path = installer.config_home(ctx.home, ctx.environ) / lib.CONFIG_RELATIVE_PATH
    parts = sorted(plugin.shipped())
    with contextlib.nullcontext() if ctx.dry_run else plugin.config_lock(path):
        if os.path.lexists(path):  # a link whose target is away is a config too
            return
        if not ctx.dry_run:
            plugin.write_config({plugin.OFF_KEY: parts}, path)
    print(f"{'would start' if ctx.dry_run else 'starting'} with the core pages; off: {', '.join(parts)}. "
          "Settings, Plugins in the dashboard turns each one on", file=out)


def _dashboard_config(installer: Any, ctx: Any, out) -> int:
    """The dashboard's local config, written once; and the port it names, which the closing lines name too.

    8767 where the file names none that reads (a dry run on a new machine, a port out of `runtime.read_config`'s
    range, no JSON): `dashboard.sh serve` alone opens no config and binds that port, so the lines stay true.
    """
    config = installer.config_home(ctx.home, ctx.environ) / "sd" / "dashboard.json"
    if config.exists():
        print(f"the dashboard's config is at {config}", file=out)
    elif ctx.dry_run:
        print(f"would write the dashboard's local config {config}", file=out)
    else:
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text('{"port": 8767}\n', encoding="utf-8")
        print(f"wrote the dashboard's local config {config}", file=out)
    try:
        port = json.loads(config.read_text(encoding="utf-8"))["port"]
    except (OSError, ValueError, LookupError, TypeError):
        return 8767
    return port if type(port) is int and 1024 <= port <= 65535 else 8767


def reviewer_cli(ctx: Any, pair: Any) -> str:
    """Whether the CLI of the offer `pair` is on PATH. PATH alone: asking for the sign-in runs each CLI, which is slow
    and can open a login (sd:16461). A URL entry's allowance carries no fingerprint."""
    if pair.fingerprint is None:
        return "a URL, no CLI"
    return "found" if shutil.which(pair.recipient, path=ctx.environ.get("PATH")) else "not found"


def offer_line(ctx: Any, pair: Any) -> str:
    """The offer `pair` as the consent question shows it. A URL's recipient is its netloc, whose user part can hold a
    credential: the consent line keeps it, the screen does not."""
    shown = pair if pair.fingerprint else f"{pair.entry}@{pair.recipient.rpartition('@')[2]}"
    return f"{shown}: {reviewer_cli(ctx, pair)}"


def _machine_policy(installer: Any, ctx: Any) -> bool:
    """Whether the machine's `external_reviews` answers for each repository, which `--reviewers` would replace. One
    that does not read counts: unknown, never off."""
    lib = installer.sibling("sd_lib")
    try:
        return lib.core_setting("external_reviews", installer.home_environ(ctx)) is not None
    except lib.ConfigError:
        return True


def _next_steps(installer: Any, ctx: Any, repo: Path | None, port: int, out) -> None:
    """What `--solo` ends on: where the commands are, how to start the dashboard at `port`, and each tool the machine lacks."""
    search = ctx.environ.get("PATH")
    links = installer.link_directory(ctx, installer.read_receipt(ctx.receipt))
    # The install line runs from any folder, so each command names its file in full (sd:15849).
    script = f"python3 {shlex.quote(str(ctx.checkout / 'bin' / 'sd_install.py'))}"
    print("\nThis machine stands alone: no hub, no satellite, nothing on a schedule.", file=out)
    if str(links) not in (search or "").split(os.pathsep):
        print(f"  Put the commands on PATH: export PATH=\"{links}:$PATH\"", file=out)
    # sd:15861: the command that binds the port the config names; `serve` alone binds 8767 whatever the config holds.
    print(f"  Start the dashboard: {shlex.quote(str(ctx.checkout / 'dashboard' / 'dashboard.sh'))} serve{'' if port == 8767 else f' --port {port}'}, "
          f"then open http://127.0.0.1:{port}", file=out)
    print(f"  Look at it with sample data first: {shlex.quote(str(ctx.checkout / 'dashboard' / 'dashboard.sh'))} serve --sample", file=out)
    print("  File a first task: sd task add \"Try sd\" --priority 3", file=out)
    offers = [pair for pair in installer.consent_offers(ctx, ranked=True)[0] if pair.fingerprint is not None]  # a URL entry has no CLI
    found = [pair.entry for pair in offers if reviewer_cli(ctx, pair) == "found"]
    if repo is None:
        allow = f" --reviewers {shlex.quote(found[0])}" if found and not _machine_policy(installer, ctx) else ""
        print(f"  Set a repo up: {script} --repo PATH{allow}", file=out)
    lacks = [("gh", "shipping a change needs `gh auth login`")]
    if found:
        print(f"  Reviewers found on PATH, sign-in not checked: {', '.join(found)}.", file=out)
    else:
        lacks.append((offers[0].recipient if offers else "codex",
                      "a second model reviews each change; any reviewer in providers.yaml will do"))
    for tool, why in lacks:
        if shutil.which(tool, path=search) is None:
            print(f"  Not found: {tool}. {why[0].upper()}{why[1:]}.", file=out)
    print(f"  Later: {script} --jobs on runs builds and merges unattended; sd db backup copies the "
          "database, which nothing backs up until then.", file=out)


def solo_mode(installer: Any, ctx: Any, repo: Path | None, out, reviewers: str | None = None) -> int:
    """One machine, one command (operator 2026-12-24, sd:15772): what a machine that stands alone needs, in order.

    The checks first, so an old Python, a satellite or a database of another schema stops before anything is written; then
    a new install's off list, before `--user` installs a part's skills; then `--user`, the workflow database (through
    `--repo` when a checkout is named), and the dashboard's local config. No hub, no satellite and no scheduled job: a
    lone machine is its own hub (docs/sd-db.md), and `--jobs on` adds the unattended half later.
    """
    refused = _refusal(installer, ctx)
    if refused:
        print(f"error: {refused}", file=out)
        return 2
    _starter(installer, ctx, out)
    code = installer.cmd_user(ctx, out)
    if code:
        return code
    _database(installer, ctx, repo, out)
    if repo is not None:
        code = installer.cmd_repo(ctx, repo, out, reviewers)
        if code == 2:
            return code
    _next_steps(installer, ctx, repo, _dashboard_config(installer, ctx, out), out)
    return code
