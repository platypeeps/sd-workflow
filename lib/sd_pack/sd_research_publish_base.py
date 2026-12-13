"""`sd_research_publish`'s settings: destinations, Notion scopes, the trusted conf and the repository home (pack sd:11310)."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from sd_lib import git_output, main_worktree_root


def dashboard_config(environ: Mapping[str, str]) -> Path:
    """The directory the dashboard reads `documents.conf` from.

    `<config>/project-dashboard`, `<config>` being `$SYSTEM_TOOLS_CONFIG`, else
    `$XDG_CONFIG_HOME/system`, else `~/.config/system`. This mirrors `root` and
    `config_dir` in the system repository's `lib/system_tools_config.py`, which
    `sd_dashboard/documents.py` reads `documents.conf` through since system
    350553a; change the two together. Mirrored rather than imported: a render
    runs on machines with no system checkout. Before that commit the file sat
    in the dashboard checkout, and looking there reported every listed
    repository as not registered (sd:2010).
    """
    named = environ.get("SYSTEM_TOOLS_CONFIG")
    if named:
        return Path(os.path.expanduser(named)) / "project-dashboard"
    base = environ.get("XDG_CONFIG_HOME") or os.path.join(
        environ.get("HOME") or os.path.expanduser("~"), ".config")
    return Path(os.path.expanduser(base)) / "system" / "project-dashboard"


#: Where the dashboard's per-machine configuration lives, `documents.conf`
#: among it. Read once, when the module loads, as the dashboard reads it; not
#: discovered by searching, because a search that found two would have to
#: guess which one the browser is serving.
DASHBOARD_CONFIG = dashboard_config(os.environ)

#: Durable, outside any repo, and beside the vault-write queue that already
#: works this way. `~/.claude/` and not `/tmp`: a request that a reboot deletes
#: is a mirror nobody knows went missing. One queue for every destination:
#: `bin/sd-status` reads it, and a queue per destination would mean a producer
#: and a status class per destination, which `actionable_inventory` already
#: refuses for the same reason (C-3, one producer and not three).
QUEUE = Path(
    os.environ.get("SD_MIRROR_QUEUE", "~/.claude/pending-mirror-syncs")
).expanduser()


#: The folder a Drive default writes briefs under, `Briefs/<repo>`.
BRIEFS = "Briefs"

#: The home whose workflow database an item's published URL is recorded in
#: (sd:3979). `None` is `$HOME`, read at call time as `sd_db` reads it; on a
#: satellite that database is the hub's. A test points it at a fixture.
DATABASE_HOME: Path | None = None

#: How long, in milliseconds, recording a URL waits for the database's lock.
#: Short: the render runs in a git hook, and a record that does not land is
#: retried by the next render or drain.
DATABASE_BOUND = 5000

#: Where the dashboard's HTML is written, relative to the repo. Gitignored:
#: it is generated on every commit, and a generated tree in history turns each
#: render into a diff nobody reads. It replaces `build/`, which was both the
#: rendering scratch space and the published directory -- one of which belongs
#: in the repo's own layout and the other of which is a publication surface.
DASHBOARD_DIR = Path("docs") / "dashboard"


class Destination(NamedTuple):
    """One outward place a document may be designated for.

    The dashboard is deliberately absent: it is a local write a render performs
    itself, so it takes no queue, connector or drain.
    This table is what leaves the machine.

    `what` is optional: absent, the drain creates the page or file and writes
    the id it got back into the designation, which the contract's drain step 4
    requires; present, the drain updates that one rather than creating a second
    copy on every render.
    """

    #: The DOCS key the user writes, and the `destination` field of a request.
    name: str
    #: The field naming the container the mirror is written into.
    where: str
    #: The optional field: the existing page or file to update in place.
    what: str
    #: How a report and a status row name the container, in words.
    noun: str
    #: The container a designation that names none falls back to, as a format
    #: string over the repo name. Every destination has one, so no designation
    #: has to name a container to be valid. Notion resolves its own per scope
    #: in `notion_target`, so its entry here is empty.
    default: str = ""


#: Adding a destination is a row here plus a drain step in the contract. It is
#: deliberately not open-ended: an unknown key in a DOCS entry is a typo, and a
#: table that accepted anything would queue a mirror to a place nothing drains.
DESTINATIONS = (
    # `space` is the key a designation writes, and the label a request carries.
    # The container a Notion drain resolves is `space_id`, set by
    # `notion_target`; this row never resolves one.
    Destination("notion", "space", "page", "Notion folder"),
    Destination("drive", "folder", "file", "Drive folder",
                default=BRIEFS + "/%s"),
)

#: The row a request's `destination` field names. Derived rather than written
#: twice, so a destination added to the table above is reachable from a queued
#: request without anything else being remembered.
BY_NAME = {dest.name: dest for dest in DESTINATIONS}

class NotionScope(NamedTuple):
    """One Notion default destination: the setting that names it, in words.

    The folder itself is neither a name nor an id written here. A name cannot
    be: a lookup that finds nothing returns an empty result rather than an
    error, so a rename would move every default mirror to nowhere and tell no
    one -- and both of this maintainer's folders have been renamed once
    already. An id cannot be either: a page id belongs to one Notion account,
    and a default shipped in this file would send another operator's brief to
    a page they do not own. So the id is the operator's to configure, and this
    table holds the key it is configured under.
    """

    #: `private` or `team`: which Notion space the mirror may reach.
    scope: str
    #: The `sd config` key holding this operator's folder page id, a
    #: workflow database row (`publish_setting`).
    setting: str
    #: How a report and a status row name the folder, over the repo name. The
    #: configured folder's own name is not knowable here, and guessing one
    #: would print a label no operator's Notion has to agree with.
    phrase: str


#: Where a Notion mirror goes when the designation names no folder.
#:
#: Private is the default and the team space is the opt-in, because the two
#: mistakes are not symmetric. A brief the team cannot see is repaired by
#: adding `team=True` and draining again. A private brief in a shared team
#: space has already been seen by the team, and deleting it does not undo that.
#: So the direction that is recoverable is the one that happens by accident.
NOTION_SCOPES = {
    False: NotionScope("private", "sd.notion_private_folder",
                       "your private Notion briefs folder, under %s"),
    True: NotionScope("team", "sd.notion_team_folder",
                      "your team Notion briefs folder, under %s"),
}

#: The variable each publish setting was read from before it was a row
#: (sd:5141). It answers only while the database holds no row for the key, so
#: a machine publishes as before until its values are imported.
SETTING_VARIABLES = {
    "sd.notion_private_folder": "SD_NOTION_PRIVATE_FOLDER",
    "sd.notion_team_folder": "SD_NOTION_TEAM_FOLDER",
    "sd.notion_experiments": "SD_NOTION_EXPERIMENTS",
    "sd.notion_experiment_tasks": "SD_NOTION_EXPERIMENT_TASKS",
}

#: The environment the old setting variables, `SD_MIRROR_REQUEUE`, `SD_MIRROR_DRY_RUN`,
#: `SD_PUBLISH_FROM_WORKTREE` and `SD_SKIP_MIRROR` are read out of. A module attribute for the same
#: reason `QUEUE` and `VAULT` are: a test points it at a fixture rather than
#: at the machine running the test.
ENVIRON: dict[str, str] = dict(os.environ)

#: A Notion page id: 32 hex digits, dashed or not, alone or ending a page's
#: URL path. `space=` may be written either way, and so may the configured
#: default, so naming a folder never costs the designation its id resolution.
NOTION_ID = re.compile(
    r"(?:^|[/-])([0-9a-fA-F]{8}-?(?:[0-9a-fA-F]{4}-?){3}[0-9a-fA-F]{12})$")


def notion_id(value: str) -> str:
    """The Notion page id `value` names, or `""` when it names none.

    Read off the URL *path*, so a query string and a fragment are both gone
    before the id is looked for. A copied link often carries `#<block id>`,
    and matching against the whole link found no id at all -- which read as
    "this is a folder name" and sent the drain looking for a folder called
    `https://...`.

    Returned verbatim rather than normalised: the id goes to a connector, and
    rewriting the operator's spelling of it is a second thing that can be wrong.
    """
    try:
        path = urlsplit(value.strip()).path
    except ValueError:  # `https://[bad` names no page; one bad pin must not stop the batch (sd:12038 review)
        return ""
    found = NOTION_ID.search(path.rstrip("/"))
    return found.group(1) if found else ""

#: The dashboard builds a URL from the key, so the key is what a URL may carry.
#: Mirrored from `sd_dashboard/documents.py`, which rejects anything else.
KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def documents_conf() -> Path:
    return DASHBOARD_CONFIG / "documents.conf"


#: Where a render by hand records the sha256 of the research.conf.py it
#: executed, under the git directory. Every hook trigger renders only a config
#: whose digest this holds, and carries the same name as `TRUSTED` because an
#: installed hook imports nothing from here (sd:1376).
TRUSTED_CONF = "sd-research-conf.sha256"

#: What the hook sets, to its trigger's name, for the render it runs. The hook
#: spells it again for the same reason as `TRUSTED`.
TRIGGER_ENV = "SD_RESEARCH_TRIGGER"


def automatic_render() -> str | None:
    """What ran this render, when it was not the operator: None by hand.

    The hook says so in `TRIGGER_ENV`. An earlier hook body, still installed
    until `init-hook` replaces it, runs the render and says nothing, so a render
    git runs counts too: git sets `GIT_EXEC_PATH` for every hook it runs, and a
    shell does not.
    """
    return os.environ.get(TRIGGER_ENV) or ("git" if os.environ.get("GIT_EXEC_PATH") else None)


def conf_trusted(repo: Path, source: bytes) -> bool:
    """Whether a render by hand has recorded `source` as read."""
    record = git_output(["rev-parse", "--git-path", TRUSTED_CONF], repo)
    if not record:
        return False
    try:
        recorded = (Path(repo) / record).read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return recorded == hashlib.sha256(source).hexdigest()


def trust_conf(repo: Path, source: bytes) -> None:
    """Record `source`, the research.conf.py a render by hand executed, as read.

    A render by hand is the operator's own command, so what it executed is
    what they vouch for. Nothing automatic calls this: a commit, a pull or a
    checkout says nothing about a config nobody opened. Outside a git checkout
    there is no hook to read the record, and nothing is written.
    """
    record = git_output(["rev-parse", "--git-path", TRUSTED_CONF], repo)
    if record:
        (Path(repo) / record).write_text(hashlib.sha256(source).hexdigest() + "\n", encoding="utf-8")


#: The namespace key `execute_conf` sets to the sha256 of the bytes it
#: executed: render's manifest says which config it describes.
CONF_DIGEST = "__conf_sha256__"


def execute_conf(repo: Path, verb: str) -> dict[str, Any] | None:
    """The namespace `repo`'s research.conf.py builds, or None when it has none.

    The one place a verb executes the config: `render`, `publish` and
    `review` all did, and only `render` checked the record (sd:1376), so a
    `publish` after a pull ran a config nobody read (sd:3513). A run nobody
    typed executes only a recorded config, checked on the bytes it executes,
    and records nothing; a run by hand records what it executed.
    """
    conf = Path(repo) / "research.conf.py"
    if not conf.is_file():
        return None
    source = conf.read_bytes()
    trigger = automatic_render()
    if trigger and not conf_trusted(repo, source):
        raise SystemExit(
            "%s: no command by hand has executed this research.conf.py, and "
            "`sd-research-kit %s` executes it; read it, then run `sd-research-kit "
            "render`. docs/dashboard/ is stale until then" % (trigger, verb))
    ns: dict[str, Any] = {}
    # nosec B102 - research.conf.py is a file in the repo being rendered, at the
    # same trust level as this script, and the format needs execution: at least
    # one live config builds its DOCS list with a loop.
    exec(compile(source, str(conf), "exec"), ns)  # nosec B102
    # Set after the run, so the config cannot name a digest of its own.
    ns[CONF_DIGEST] = hashlib.sha256(source).hexdigest()
    if not trigger:
        trust_conf(repo, source)
    return ns


def project_label(repo: Path, project: str | None) -> str:
    """The research badge and dashboard label: `PROJECT`, or one fallback.

    One fallback for every verb: `render` and `publish` each had their own,
    so alternating them relabelled the dashboard row on every run (sd:3513).
    The repository's name, not the checkout's: a worktree is called after
    its branch, and its name is nobody's project.
    """
    return project or repo_home(repo).name.split("-")[0].upper()


def repo_home(repo: Path) -> Path:
    """The checkout that names this repository: `repo`, unless it is a linked
    worktree, in which case the main checkout it was added from.

    Everything derived from a repository's *name* -- the dashboard key, the
    vault folder, a default Notion or Drive container, the queue filename --
    reads it from here and never from the directory the render ran in. A
    worktree is a scratch checkout with a scratch name, and a render from one
    called `tc-pins` wrote `label|tc-pins|TRACE-CLASSIFIER` into the
    dashboard's tracked `documents.conf` and a `Briefs/tc-pins/` folder into
    the vault, both naming a directory that would be gone within the day.

    The files a render reads and writes stay the worktree's own: what was
    rendered is that checkout's content, and the request carries its paths.
    Only the identity comes from the main checkout.
    """
    return main_worktree_root(repo)


def linked_worktree(repo: Path) -> bool:
    """Whether `repo` is a linked worktree of some other checkout."""
    return repo_home(repo).resolve() != Path(repo).resolve()


#: The switch that lets a linked worktree publish. On the invocation and
#: named for what it does, so an operator who sets it is asking, in words,
#: for branch content to become the canonical copy.
PUBLISH_FROM_WORKTREE = "SD_PUBLISH_FROM_WORKTREE"


#: The switch that renders without queueing a mirror, set to the reason. The
#: hook sets it for a branch checkout that lands behind its upstream: that
#: tree is about to be replaced by a pull, and a request queued from it is
#: stale text a drain may publish before the pull's render replaces it
#: (sd:1991). The dashboard still wants the render; the queue does not.
SKIP_MIRROR = "SD_SKIP_MIRROR"

#: The switch that reports what a render would queue and writes no request
#: and no receipt (sd:3515): a dry run writes nothing outside the render's own
#: `docs/dashboard/` output.
MIRROR_DRY_RUN = "SD_MIRROR_DRY_RUN"


def publish_refusal(repo: Path, copy: str) -> str:
    """Why this checkout may not publish `copy`, or `""` when it may.

    A linked worktree renders locally and publishes nothing by itself. The
    dashboard key is the *repository's*, which is what
    stopped a worktree called `tc-pins` registering itself -- but the same
    identity would let an unmerged branch overwrite the main checkout's
    pending request and inherit the page id a drain recorded for it.
    Publication is the main checkout's, and a worktree that wants it says so
    with `SD_PUBLISH_FROM_WORKTREE=1` on the invocation.

    The main checkout queues a mirror from its default branch only (sd:2019).
    The hook renders on post-checkout, so a branch switch there rewrote the
    pending request with that branch's text, and a drain in that window
    published unmerged content. A detached HEAD is off the branch too.
    The default branch is `canonical_branch`'s, whatever HEAD tracks.
    """
    if ENVIRON.get(PUBLISH_FROM_WORKTREE):
        return ""
    if linked_worktree(repo):
        return ("%s: not written from a linked worktree; run `sd-research-kit "
                "render` in %s, or set %s=1 to publish this branch's content"
                % (copy, repo_home(repo), PUBLISH_FROM_WORKTREE))
    if copy != "mirror" or git_output(["rev-parse", "--git-dir"], repo) is None:
        return ""
    branch = git_output(["symbolic-ref", "--quiet", "--short", "HEAD"], repo)
    default = canonical_branch(repo)
    if branch and branch == default:
        return ""
    where = "branch %s" % branch if branch else "a detached HEAD"
    if default is None:
        return ("%s: not queued from %s; no default branch resolves (origin/HEAD "
                "is unset): run `git remote set-head origin --auto`, or set %s=1 "
                "to publish this branch's content"
                % (copy, where, PUBLISH_FROM_WORKTREE))
    return ("%s: not queued from %s; the main checkout queues from %s only, "
            "or set %s=1 to publish this branch's content"
            % (copy, where, default, PUBLISH_FROM_WORKTREE))


def canonical_branch(repo: Path) -> str | None:
    """The branch the main checkout publishes from, or None when none resolves.

    Read from `origin` and never from HEAD's tracking remote: a feature branch
    that tracks a fork whose default is that branch would otherwise name
    itself canonical and publish unmerged content. With an `origin`, only
    `origin/HEAD` names it: an `origin/main` or a local `main` can exist
    beside a different default, so a conventional name proves nothing. Only a
    checkout with no `origin` falls back to a local `main` or `master`. None
    holds the mirror: no branch then matches, and the refusal names
    `git remote set-head origin --auto`.
    """
    named = git_output(["symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"], repo)
    if named and named.startswith("origin/"):
        return named[len("origin/"):]
    if git_output(["remote", "get-url", "origin"], repo) is not None:
        return None
    for name in ("main", "master"):
        if git_output(["rev-parse", "--verify", "--quiet", "refs/heads/" + name], repo) is not None:
            return name
    return None


def repo_key(repo: Path) -> str:
    """A short lowercase key from the repository's directory name.

    Derived and not configured: a key the repo chose for itself could collide
    with another repo's, and the collision would surface as one repo's
    documents silently replacing the other's in the listing. The name is the
    main checkout's, whichever worktree is rendering; see `repo_home`.
    """
    stem = repo_home(repo).name.lower()
    stem = re.sub(r"[^a-z0-9._-]+", "-", stem).strip("-.")
    return stem or "docs"


def _shown(directory: Path) -> str:
    """`~` and not the absolute path: `documents.conf` is shared across
    machines, and an absolute path under one machine's home is wrong on the
    next."""
    home = str(Path.home())
    shown = str(directory)
    if shown == home or shown.startswith(home + os.sep):
        shown = "~" + shown[len(home) :]
    return shown


def _own_row(repo: Path, path: str) -> bool:
    """Whether a row's directory is inside this repository, so ours to rewrite.

    A row naming another repository's directory is a collision to report, not
    a row to take. `build/` and `docs/dashboard/` are both inside this one.
    """
    try:
        return Path(path).expanduser().is_relative_to(repo)
    except (OSError, ValueError):
        return False


def register_root(repo: Path, label: str, directory: Path) -> str:
    """Register this repo with the dashboard, once.

    The dashboard finds `docs/dashboard/` by itself, so the default location
    needs no row at all: its name is the workflow database's `view` row, set
    on the Documents page, and a `label|` line is no longer read (sd:3986,
    sd:4631). Writing one on every render only filled the file with lines
    the page then lists as stale. `root|<key>|<label>|<directory>` stays for
    a directory the dashboard cannot find -- somewhere outside
    `docs/dashboard/` -- which is the only thing a row can say that the disk
    does not.

    A `root|` row this repository wrote for a directory it has since left
    (`build/`, or the default written down as a path) is retired, because it
    outranks the directory the dashboard would find. A `label|` row is left
    where it is: the page names it, and Rename replaces it.

    Returns a one-line report. Never raises on a missing dashboard: a machine
    without the dashboard checked out still renders its documents, and failing
    the render would make the reading form hostage to the listing.
    """
    conf = documents_conf()
    found = directory == repo / DASHBOARD_DIR
    key = repo_key(repo)
    if not conf.is_file():
        if found:
            return "dashboard: finds %s by itself; no row to write" % key
        return ("dashboard not registered: no %s; create it, or set SYSTEM_TOOLS_CONFIG "
                "to the folder that holds project-dashboard/" % conf)

    if not KEY.fullmatch(key):
        return "dashboard not registered: %r is not a usable key" % key

    shown = _shown(directory)
    line = None if found else "root|%s|%s|%s" % (key, label, shown)

    text = conf.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    for index, existing in enumerate(lines):
        parts = [p.strip() for p in existing.strip().split("|")]
        if not (parts[0] == "root" and len(parts) == 4 and parts[1] == key):
            continue
        # A row naming a directory outside this repository belongs to
        # something else, whatever it calls itself.
        if not _own_row(repo, parts[3]):
            return ("dashboard: %s already names %s; left alone. The key is this "
                    "checkout's name: rename one checkout, or remove that row from %s"
                    % (key, parts[3], conf))
        if existing.strip() == line:
            return "dashboard: already registered as %s" % key
        # Ours, and saying the wrong thing: rewritten in place, or retired
        # when the dashboard finds the directory itself, because two rows
        # for one key is the drift twice over.
        if line is None:
            del lines[index]
            conf.write_text("".join(lines), encoding="utf-8")
            return "dashboard: retired the row for %s; it finds docs/dashboard by itself" % key
        lines[index] = line + "\n"
        conf.write_text("".join(lines), encoding="utf-8")
        return "dashboard: moved %s off %s -> %s" % (key, parts[3], shown)

    if line is None:
        return "dashboard: finds %s by itself; no row to write" % key
    with conf.open("a", encoding="utf-8") as handle:
        if not text.endswith("\n"):
            handle.write("\n")
        handle.write(line + "\n")
    return "dashboard: registered %s -> %s" % (key, shown)


def revision(repo: Path) -> str:
    """The commit the render was made from, or `unknown` outside a checkout.

    Through `sd_lib.git_output` rather than a subprocess call of its own:
    `tests/test_git_policy.py` allows one git policy in `bin/`, and a second
    would mean a second timeout and a second answer to what a failure means.
    """
    return git_output(["rev-parse", "HEAD"], repo) or "unknown"
